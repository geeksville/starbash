import logging
import os
import platform
import types
from importlib.metadata import PackageNotFoundError, version
from typing import Any

from sentry_sdk.integrations.excepthook import ExcepthookIntegration

import starbash
import starbash.url as url
from starbash import _is_test_env
from starbash.check_version import is_connected

# Default to no analytics/auto crash reports
analytics_allowed = False

# Canonical defaults for the user's analytics preferences.  These mirror the
# comments in ``templates/userconfig.toml`` and are the source of truth for every
# front end: the core (``app.py``), the CLI setup (``commands/user.py``) and the
# GUI settings page / first-run wizard all read the preference through
# ``analytics_enabled`` / ``analytics_include_user`` below, so an unset
# preference is treated identically everywhere.
DEFAULT_ANALYTICS_ENABLED = True
DEFAULT_ANALYTICS_INCLUDE_USER = False

__all__ = [
    "analytics_setup",
    "analytics_shutdown",
    "analytics_start_transaction",
    "analytics_start_span",
    "analytics_exception",
    "is_development_environment",
    "NopAnalytics",
    "DEFAULT_ANALYTICS_ENABLED",
    "DEFAULT_ANALYTICS_INCLUDE_USER",
    "analytics_enabled",
    "analytics_include_user",
]


def analytics_enabled(repo: Any) -> bool:
    """Return whether the user has opted into analytics/crash reports.

    Args:
        repo: the user preferences repo (or any object with a ``get(key, default)``).
    """
    return bool(repo.get("analytics.enabled", DEFAULT_ANALYTICS_ENABLED))


def analytics_include_user(repo: Any) -> bool:
    """Return whether the user's email may be attached to reports.

    Args:
        repo: the user preferences repo (or any object with a ``get(key, default)``).
    """
    return bool(repo.get("analytics.include_user", DEFAULT_ANALYTICS_INCLUDE_USER))


def _starbash_version() -> str | None:
    """Return the installed starbash version, or None if it isn't installed.

    Mirrors the lookup used in ``app.py`` / ``check_version.py``.  It can fail
    when running from an uninstalled source checkout or a bare source bundle, so
    we never let a missing distribution stop analytics from initialising.
    """
    try:
        return version("starbash")
    except PackageNotFoundError:
        return None


def analytics_setup(allowed: bool = False, user_email: str | None = None) -> None:
    global analytics_allowed
    analytics_allowed = allowed
    if analytics_allowed and is_connected():
        import sentry_sdk
        from sentry_sdk.integrations.logging import LoggingIntegration

        # Suppress urllib3 connection retry warnings from Sentry's HTTP client
        logging.getLogger("urllib3.connectionpool").setLevel(logging.ERROR)

        logging.info(
            f"Analytics/crash-reports enabled.  To change [link={url.analytics_docs}]click here[/link]",
            extra={"markup": True},
        )
        sentry_sdk.init(
            dsn="https://e9496a4ea8b37a053203a2cbc10d64e6@o209837.ingest.us.sentry.io/4510264204132352",
            release=_starbash_version(),
            data_collection={},
            traces_sample_rate=1.0,
            # A Ctrl+C (KeyboardInterrupt) is the user asking us to stop, not a
            # crash.  Sentry would otherwise report one that lands during
            # interpreter shutdown - e.g. while the publish flow's blob-upload
            # thread pool is joined at exit (concurrent.futures.thread joins its
            # non-daemon workers from a threading atexit hook) - as an unhandled
            # error.  It reaches Sentry through the Typer integration, which wraps
            # ``typer.main.except_hook`` (the effective ``sys.excepthook``), so
            # ``disabled_integrations`` below does not cover it.
            ignore_errors=[KeyboardInterrupt],
            disabled_integrations=[
                ExcepthookIntegration()
            ],  # This line removes the aggressive unhandled exception catcher
            integrations=[
                LoggingIntegration(
                    # sentry-sdk 3.0 renamed the integration's options: the old
                    # `sentry_logs_level` (logs as events) is now `level`, and the
                    # old `level` (breadcrumbs) is now `breadcrumb_level`.
                    level=logging.INFO,  # Capture INFO and above as logs (general usage)
                    event_level=None,  # Don't automatically convert error messages to sentry events
                    breadcrumb_level=starbash.log_filter_level,  # Capture INFO and above as breadcrumbs (used for exception reports)
                ),
            ],
        )

        if user_email:
            sentry_sdk.set_user({"email": user_email})
    else:
        logging.info(
            f"Analytics/crash-reports disabled.  To learn more [link={url.analytics_docs}]click here[/link]",
            extra={"markup": True},
        )


def analytics_shutdown() -> None:
    """Shut down the analytics service, if enabled."""
    if analytics_allowed:
        import sentry_sdk

        sentry_sdk.flush()


def is_development_environment() -> bool:
    """Detect if running in a development environment."""
    # Check for explicit environment variable
    if os.getenv("SENTRY_ENVIRONMENT") == "development":
        return True

    # Check if running under VS Code
    if any(k.startswith("VSCODE_") for k in os.environ):
        return True

    return False


def analytics_exception(exc: BaseException) -> bool:
    """Report an exception to the analytics service, if enabled.
    return True to suppress exception propagation/log messages"""

    # A user interrupt (Ctrl+C) is a deliberate stop, never a software bug, so we
    # never report it.  ``analytics_setup`` also configures Sentry with
    # ``ignore_errors=[KeyboardInterrupt]``; this guard keeps the promise for any
    # report that reaches us directly.
    if isinstance(exc, KeyboardInterrupt):
        logging.info("Interrupted by user (KeyboardInterrupt); not reporting as an error.")
        return False

    if is_development_environment():
        return False  # We want to let devs see full exception traces

    if analytics_allowed:
        import sentry_sdk

        if _is_test_env:
            report_id = "TESTING-ENVIRONMENT"
        else:
            report_id = sentry_sdk.capture_exception(exc)

        logging.info(
            f"""An unexpected error has occurred and been reported.  Thank you for your help.
                If you'd like to chat with the devs about it, please click
                [link={url.new_issue(str(report_id))}]here[/link] to open an issue.""",
            extra={"markup": True},
        )
    else:
        logging.error(
            f"""An unexpected error has occurred. Automated crash reporting is disabled,
                      but we encourage you to contact the developers
                      at [link={url.new_issue()}]here[/link] and we will try to help.

                      The full exception is: {exc}""",
            extra={"markup": True},
        )
    return True


class NopAnalytics:
    """Used when users have disabled analytics/crash reporting."""

    def __enter__(self) -> "NopAnalytics":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: types.TracebackType | None,
    ) -> bool:
        return False

    def set_attribute(self, key: str, value: Any) -> None:
        pass


def analytics_start_span(**kwargs: Any) -> Any:
    """Start an analytics/tracing span if analytics is enabled, otherwise return a no-op context manager.

    arguments (example):
        name="operation-name", op="category"
    """
    if analytics_allowed:
        import sentry_sdk

        # sentry-sdk 3.0 dropped the `op` kwarg on `start_span()` (OTel-style);
        # carry the operation through as a span attribute instead.
        op = kwargs.pop("op", None)
        span = sentry_sdk.start_span(**kwargs)
        if op is not None:
            span.set_attribute("sentry.op", op)
        return span
    else:
        return NopAnalytics()


def analytics_start_transaction(**kwargs: Any) -> Any:
    """Start an analytics/tracing transaction if analytics is enabled, otherwise return a no-op context manager."""
    if analytics_allowed:
        import sentry_sdk

        # sentry-sdk 3.0 removed `start_transaction()` and the `op` kwarg on
        # `start_span()`; `start_span()` with no active span creates the root
        # span (the transaction now), so carry the operation as an attribute.
        op = kwargs.pop("op", None)
        r = sentry_sdk.start_span(**kwargs)
        if op is not None:
            r.set_attribute("sentry.op", op)

        # include key OS info (sentry-sdk 3.0 renamed Span.set_data to set_attribute)
        r.set_attribute("os.name", platform.system())
        r.set_attribute("os.release", platform.release())
        r.set_attribute("os.architecture", platform.machine())

        return r
    else:
        return NopAnalytics()
