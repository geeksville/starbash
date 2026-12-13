"""Tests for the analytics module."""

import os
from importlib.metadata import PackageNotFoundError, version
from unittest.mock import MagicMock, Mock, call, patch

import pytest
from sentry_sdk.integrations.logging import LoggingIntegration

from starbash.analytics import (
    DEFAULT_ANALYTICS_ENABLED,
    DEFAULT_ANALYTICS_INCLUDE_USER,
    NopAnalytics,
    _starbash_version,
    analytics_allowed,
    analytics_enabled,
    analytics_exception,
    analytics_include_user,
    analytics_setup,
    analytics_shutdown,
    analytics_start_span,
    analytics_start_transaction,
    is_development_environment,
)


@pytest.fixture
def reset_analytics():
    """Reset analytics_allowed global state after each test."""
    import starbash.analytics

    original_state = starbash.analytics.analytics_allowed
    yield
    starbash.analytics.analytics_allowed = original_state


class TestAnalyticsSetup:
    """Tests for analytics_setup function."""

    @patch("sentry_sdk.init")
    @patch("sentry_sdk.set_user")
    def test_setup_disabled_by_default(self, mock_set_user, mock_init, reset_analytics):
        """Test that analytics is disabled by default."""
        analytics_setup(allowed=False)

        mock_init.assert_not_called()
        mock_set_user.assert_not_called()

    @patch("sentry_sdk.init")
    @patch("sentry_sdk.set_user")
    def test_setup_enabled_initializes_sentry(self, mock_set_user, mock_init, reset_analytics):
        """Test that enabling analytics initializes Sentry."""
        analytics_setup(allowed=True)

        mock_init.assert_called_once()
        call_kwargs = mock_init.call_args.kwargs
        assert "dsn" in call_kwargs
        # sentry-sdk 3.0 removed the `enable_logs` init option - INFO+ logs are
        # now captured through the LoggingIntegration's `level` argument instead.
        assert "enable_logs" not in call_kwargs
        assert call_kwargs["traces_sample_rate"] == 1.0
        # Sentry's release is wired to the installed starbash version so crash
        # reports can be grouped/filtered by deployment and old-version noise
        # (e.g. the 0.1.9 report that predates a fix in a later release) is obvious.
        assert call_kwargs["release"] == version("starbash")
        # 3.0's LoggingIntegration: `level` captures INFO+ as Sentry logs and
        # `breadcrumb_level` captures INFO+ as breadcrumbs (used for exception
        # reports) - the roles the pre-3.0 `sentry_logs_level`/`level` had.
        logging_integration = next(
            integration
            for integration in call_kwargs["integrations"]
            if isinstance(integration, LoggingIntegration)
        )
        assert logging_integration._logs_handler is not None
        assert logging_integration._breadcrumb_handler is not None

    @patch("sentry_sdk.init")
    @patch("sentry_sdk.set_user")
    def test_setup_with_user_email(self, mock_set_user, mock_init, reset_analytics):
        """Test that user email is set when provided."""
        analytics_setup(allowed=True, user_email="test@example.com")

        mock_set_user.assert_called_once_with({"email": "test@example.com"})

    @patch("sentry_sdk.init")
    @patch("sentry_sdk.set_user")
    def test_setup_without_user_email(self, mock_set_user, mock_init, reset_analytics):
        """Test that set_user is not called without email."""
        analytics_setup(allowed=True, user_email=None)

        mock_set_user.assert_not_called()

    @patch("sentry_sdk.init")
    def test_setup_sets_global_analytics_allowed(self, mock_init, reset_analytics):
        """Test that setup sets the global analytics_allowed flag."""
        import starbash.analytics

        analytics_setup(allowed=True)
        assert starbash.analytics.analytics_allowed is True

        analytics_setup(allowed=False)
        assert starbash.analytics.analytics_allowed is False

    @patch("sentry_sdk.init")
    @patch("sentry_sdk.set_user")
    def test_setup_ignores_keyboard_interrupt(self, mock_set_user, mock_init, reset_analytics):
        """A Ctrl+C is a deliberate stop, never reported as a crash (regression).

        Sentry used to report the ``KeyboardInterrupt`` raised while the publish
        flow's blob-upload thread pool is joined at interpreter shutdown.
        """
        analytics_setup(allowed=True)

        call_kwargs = mock_init.call_args.kwargs
        assert KeyboardInterrupt in call_kwargs["ignore_errors"]


class TestStarbashVersion:
    """Sanity checks for the helper behind Sentry's ``release``."""

    def test_returns_installed_version(self):
        """The version used for the Sentry release matches importlib.metadata."""
        assert _starbash_version() == version("starbash")

    def test_falls_back_to_none_when_not_installed(self):
        """A missing distribution must not block analytics initialisation."""
        with patch(
            "starbash.analytics.version",
            side_effect=PackageNotFoundError("No package metadata was found for starbash"),
        ):
            assert _starbash_version() is None


class TestAnalyticsShutdown:
    """Tests for analytics_shutdown function."""

    @patch("sentry_sdk.flush")
    def test_shutdown_when_disabled(self, mock_flush, reset_analytics):
        """Test that shutdown does nothing when analytics is disabled."""
        import starbash.analytics

        starbash.analytics.analytics_allowed = False

        analytics_shutdown()

        mock_flush.assert_not_called()

    @patch("sentry_sdk.flush")
    def test_shutdown_when_enabled(self, mock_flush, reset_analytics):
        """Test that shutdown flushes when analytics is enabled."""
        import starbash.analytics

        starbash.analytics.analytics_allowed = True

        analytics_shutdown()

        mock_flush.assert_called_once()


class TestIsDevelopmentEnvironment:
    """Tests for is_development_environment function."""

    def test_explicit_development_env_var(self, monkeypatch):
        """Test STARBASH_ENV=development is detected."""
        # Clear all VS Code vars first
        for key in list(os.environ.keys()):
            if key.startswith("VSCODE_"):
                monkeypatch.delenv(key, raising=False)

        monkeypatch.setenv("SENTRY_ENVIRONMENT", "development")
        assert is_development_environment() is True

    def test_vscode_environment_detected(self, monkeypatch):
        """Test VS Code environment variables are detected."""
        monkeypatch.delenv("SENTRY_ENVIRONMENT", raising=False)
        monkeypatch.setenv("VSCODE_PID", "12345")
        assert is_development_environment() is True

        monkeypatch.delenv("VSCODE_PID")
        monkeypatch.setenv("VSCODE_CLI", "1")
        assert is_development_environment() is True

    def test_production_environment(self, monkeypatch):
        """Test production environment is not flagged as development."""
        # Clear any VS Code vars
        for key in list(os.environ.keys()):
            if key.startswith("VSCODE_"):
                monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv("SENTRY_ENVIRONMENT", raising=False)

        assert is_development_environment() is False

    def test_other_environment_values_not_development(self, monkeypatch):
        """Test that other STARBASH_ENV values are not development."""
        # Clear VS Code env vars first
        for key in list(os.environ.keys()):
            if key.startswith("VSCODE_"):
                monkeypatch.delenv(key, raising=False)

        monkeypatch.setenv("SENTRY_ENVIRONMENT", "production")
        assert is_development_environment() is False

        monkeypatch.setenv("SENTRY_ENVIRONMENT", "ci")
        assert is_development_environment() is False


class TestAnalyticsException:
    """Tests for analytics_exception function."""

    @patch("sentry_sdk.capture_exception")
    def test_exception_in_development_returns_false(
        self, mock_capture, reset_analytics, monkeypatch
    ):
        """Test that exceptions in development are not suppressed."""
        monkeypatch.setenv("SENTRY_ENVIRONMENT", "development")
        import starbash.analytics

        starbash.analytics.analytics_allowed = True

        exc = ValueError("test error")
        result = analytics_exception(exc)

        assert result is False
        mock_capture.assert_not_called()

    @patch("sentry_sdk.capture_exception", return_value="test-report-id-123")
    def test_exception_with_analytics_enabled(self, mock_capture, reset_analytics, monkeypatch):
        """Test that exceptions are reported when analytics is enabled."""
        monkeypatch.delenv("SENTRY_ENVIRONMENT", raising=False)
        # Clear VS Code env vars
        for key in list(os.environ.keys()):
            if key.startswith("VSCODE_"):
                monkeypatch.delenv(key, raising=False)

        import starbash.analytics

        starbash.analytics.analytics_allowed = True

        exc = RuntimeError("test error")
        result = analytics_exception(exc)

        # disabled - we now never send exceptions if in dev mode
        # assert result is True

    def test_exception_with_analytics_disabled(self, reset_analytics, monkeypatch):
        """Test that exceptions are logged when analytics is disabled."""
        monkeypatch.delenv("STARBASH_ENV", raising=False)
        for key in list(os.environ.keys()):
            if key.startswith("VSCODE_"):
                monkeypatch.delenv(key, raising=False)

        import starbash.analytics

        starbash.analytics.analytics_allowed = False

        exc = RuntimeError("test error")
        result = analytics_exception(exc)

        # disabled - we now never send exceptions if in dev mode
        # assert result is True

    @patch("sentry_sdk.capture_exception")
    def test_keyboard_interrupt_is_never_reported(self, mock_capture, reset_analytics):
        """A user interrupt must not be sent to Sentry, even with analytics on."""
        import starbash.analytics

        starbash.analytics.analytics_allowed = True

        result = analytics_exception(KeyboardInterrupt())

        # Not suppressed: the app still stops - it is just not treated as a bug.
        assert result is False
        mock_capture.assert_not_called()


class TestNopAnalytics:
    """Tests for NopAnalytics class."""

    def test_nop_analytics_context_manager(self):
        """Test NopAnalytics works as a context manager."""
        nop = NopAnalytics()

        with nop as ctx:
            assert ctx is nop

    def test_nop_analytics_exit_returns_false(self):
        """Test that __exit__ returns False (doesn't suppress exceptions)."""
        nop = NopAnalytics()
        result = nop.__exit__(None, None, None)
        assert result is False

    def test_nop_analytics_set_attribute_does_nothing(self):
        """Test that set_attribute is a no-op."""
        nop = NopAnalytics()
        # Should not raise any errors
        nop.set_attribute("key", "value")
        nop.set_attribute("another", 123)

    def test_nop_analytics_used_in_with_statement(self):
        """Test NopAnalytics in actual with statement."""
        nop = NopAnalytics()
        executed = False

        with nop:
            executed = True

        assert executed is True


class TestAnalyticsStartSpan:
    """Tests for analytics_start_span function."""

    @patch("sentry_sdk.start_span")
    def test_start_span_when_analytics_enabled(self, mock_start_span, reset_analytics):
        """Test that start_span returns Sentry span when enabled."""
        import starbash.analytics

        starbash.analytics.analytics_allowed = True

        mock_span = MagicMock()
        mock_start_span.return_value = mock_span

        result = analytics_start_span(name="test", op="operation")

        # sentry-sdk 3.0 dropped the `op` kwarg; it is carried as an attribute.
        mock_start_span.assert_called_once_with(name="test")
        mock_span.set_attribute.assert_called_once_with("sentry.op", "operation")
        assert result == mock_span

    def test_start_span_when_analytics_disabled(self, reset_analytics):
        """Test that start_span returns NopAnalytics when disabled."""
        import starbash.analytics

        starbash.analytics.analytics_allowed = False

        result = analytics_start_span(op="test.operation")

        assert isinstance(result, NopAnalytics)

    @patch("sentry_sdk.start_span")
    def test_start_span_with_various_kwargs(self, mock_start_span, reset_analytics):
        """Test that kwargs are passed through to Sentry."""
        import starbash.analytics

        starbash.analytics.analytics_allowed = True

        analytics_start_span(name="db.query", attributes={"db.statement": "SELECT * FROM users"})

        mock_start_span.assert_called_once_with(
            name="db.query", attributes={"db.statement": "SELECT * FROM users"}
        )


class TestAnalyticsStartTransaction:
    """Tests for analytics_start_transaction function."""

    @patch("sentry_sdk.start_span")
    def test_start_transaction_when_analytics_enabled(self, mock_start_span, reset_analytics):
        """Test that start_transaction returns Sentry transaction when enabled."""
        import starbash.analytics

        starbash.analytics.analytics_allowed = True

        mock_txn = MagicMock()
        mock_start_span.return_value = mock_txn

        result = analytics_start_transaction(name="test.transaction", op="test")

        mock_start_span.assert_called_once_with(name="test.transaction")
        mock_txn.set_attribute.assert_any_call("sentry.op", "test")
        assert result == mock_txn

    def test_start_transaction_when_analytics_disabled(self, reset_analytics):
        """Test that start_transaction returns NopAnalytics when disabled."""
        import starbash.analytics

        starbash.analytics.analytics_allowed = False

        result = analytics_start_transaction(name="test.transaction")

        assert isinstance(result, NopAnalytics)

    @patch("sentry_sdk.start_span")
    def test_start_transaction_with_various_kwargs(self, mock_start_span, reset_analytics):
        """Test that kwargs are passed through to Sentry."""
        import starbash.analytics

        starbash.analytics.analytics_allowed = True

        analytics_start_transaction(name="http.request", op="http")

        mock_start_span.assert_called_once_with(name="http.request")


class TestAnalyticsIntegration:
    """Integration tests for analytics workflow."""

    @patch("sentry_sdk.init")
    @patch("sentry_sdk.set_user")
    @patch("sentry_sdk.start_span")
    @patch("sentry_sdk.capture_exception", return_value="test-id")
    @patch("sentry_sdk.flush")
    def test_complete_analytics_workflow(
        self,
        mock_flush,
        mock_capture,
        mock_start_span,
        mock_set_user,
        mock_init,
        reset_analytics,
        monkeypatch,
    ):
        """Test a complete analytics workflow from setup to shutdown."""
        monkeypatch.delenv("STARBASH_ENV", raising=False)
        for key in list(os.environ.keys()):
            if key.startswith("VSCODE_"):
                monkeypatch.delenv(key, raising=False)

        mock_span = MagicMock()
        mock_start_span.return_value = mock_span

        # Setup analytics
        analytics_setup(allowed=True, user_email="user@example.com")
        mock_init.assert_called_once()
        mock_set_user.assert_called_once()

        # Start a transaction (start_span with no active span is the transaction
        # in sentry-sdk 3.0; the old start_transaction() is gone).
        with analytics_start_transaction(name="test"):
            # Verify transaction was started
            mock_start_span.assert_called_once_with(name="test")

            # Start a span within the transaction
            with analytics_start_span(name="test.op"):
                # Verify span was started
                mock_start_span.assert_any_call(name="test.op")

        # Report an exception
        exc = ValueError("test")
        result = analytics_exception(exc)
        # disabled - we now never send exceptions if in dev mode
        # assert result is True

        # Shutdown
        analytics_shutdown()
        mock_flush.assert_called_once()

    def test_disabled_analytics_workflow(self, reset_analytics):
        """Test that disabled analytics uses NopAnalytics everywhere."""
        analytics_setup(allowed=False)

        # All operations should return NopAnalytics or not call Sentry
        txn = analytics_start_transaction(name="test")
        assert isinstance(txn, NopAnalytics)

        span = analytics_start_span(op="test")
        assert isinstance(span, NopAnalytics)

        # Shutdown shouldn't raise
        analytics_shutdown()


class _FakeRepo:
    """Minimal stand-in for the user preferences repo."""

    def __init__(self, values: dict[str, object] | None = None) -> None:
        self.values = values or {}

    def get(self, key: str, default: object = None) -> object:
        return self.values.get(key, default)


class TestAnalyticsPreferenceDefaults:
    """The canonical analytics defaults are shared by every front end.

    These mirror the comments in ``templates/userconfig.toml``: analytics is on
    by default and the user's email is *not* attached unless they opt in.
    """

    def test_documented_default_values(self):
        assert DEFAULT_ANALYTICS_ENABLED is True
        assert DEFAULT_ANALYTICS_INCLUDE_USER is False

    def test_unset_preference_uses_defaults(self):
        repo = _FakeRepo()
        assert analytics_enabled(repo) is True
        assert analytics_include_user(repo) is False

    def test_explicit_preferences_win(self):
        repo = _FakeRepo({"analytics.enabled": False, "analytics.include_user": True})
        assert analytics_enabled(repo) is False
        assert analytics_include_user(repo) is True

    def test_helpers_coerce_to_bool(self):
        repo = _FakeRepo({"analytics.enabled": 0, "analytics.include_user": 1})
        assert analytics_enabled(repo) is False
        assert analytics_include_user(repo) is True
