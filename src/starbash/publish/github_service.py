"""Small GitHub API client used by the GitHub Pages publisher."""

from __future__ import annotations

import base64
import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

from jinja2 import Environment

logger = logging.getLogger(__name__)


class GitHubError(RuntimeError):
    """A safe, user-facing GitHub API error without response credentials."""


class GitHubAuthenticationError(GitHubError):
    """The saved access token was rejected by GitHub."""


class GitHubTimeoutError(GitHubError):
    """A GitHub request timed out."""


class GitHubTransientError(GitHubError):
    """A GitHub request failed with a retryable server-side response."""


class GitHubSecondaryRateLimitError(GitHubError):
    """GitHub asked us to slow down (a primary or secondary rate limit).

    See GitHub's "Rate limits for the REST API": a 403/429 whose body mentions a
    rate limit means the client must back off.  ``retry_after`` carries the
    number of seconds GitHub asked us to wait, when it said so (the
    ``Retry-After`` header, or ``x-ratelimit-reset`` once the budget is gone).
    """

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        #: Seconds GitHub asked us to wait, or ``None`` when it did not say.
        self.retry_after = retry_after


GITHUB_REQUEST_ATTEMPTS = 3
GITHUB_TRANSIENT_STATUS_CODES = frozenset({500, 502, 503, 504})
#: How many times a request is retried after a rate-limit back-off.  GitHub's
#: guidance is to keep waiting an exponentially increasing time and then fail.
GITHUB_RATE_LIMIT_ATTEMPTS = 5
#: GitHub's advice when it reports a rate limit *without* a Retry-After header:
#: wait for at least one minute before retrying.
GITHUB_RATE_LIMIT_DEFAULT_COOLDOWN = 60.0
#: Bounded ladder of waits used *only* when GitHub gives no hint how long to wait
#: (no ``Retry-After`` and no ``x-ratelimit-reset``): grow from the documented
#: minute to the last value and then stay there, so repeated guesses stay bounded
#: instead of doubling without limit.
GITHUB_RATE_LIMIT_GUESS_WAITS = (60.0, 90.0, 120.0)
#: Maximum raw file size allowed for GitHub's JSON/base64 ``POST /git/blobs`` endpoint
#: (base64 expands by 4/3 and GitHub rejects blobs around 100 MiB with HTTP 422).
GITHUB_MAX_BLOB_BYTES = 95 * 1024 * 1024
#: Generous socket timeout (seconds) for large streaming release-asset uploads.
GITHUB_UPLOAD_TIMEOUT_SECONDS = 600.0


def _ratelimit_headers(headers: Any) -> tuple[int | None, float | None]:
    """Read ``x-ratelimit-remaining`` and ``x-ratelimit-reset`` from response headers.

    Returns ``(remaining, reset_epoch_seconds)``; either part is ``None`` when the
    header is missing or unparsable.  GitHub's docs call these headers "the
    authoritative source for your current rate limit status", so every response
    is checked against them (see :meth:`GitHubRateLimiter.observe`).
    """
    if headers is None:
        return None, None

    def _get(name: str) -> str | None:
        value = headers.get(name)
        return None if value is None else str(value).strip()

    remaining: int | None = None
    raw_remaining = _get("X-RateLimit-Remaining")
    if raw_remaining is not None:
        try:
            remaining = int(raw_remaining)
        except ValueError:
            remaining = None
    reset: float | None = None
    raw_reset = _get("X-RateLimit-Reset")
    if raw_reset is not None:
        try:
            reset = float(raw_reset)
        except ValueError:
            reset = None
    return remaining, reset


def _rate_limit_retry_after(exc: urllib.error.HTTPError) -> float | None:
    """Return how long GitHub asked us to wait, from the response headers.

    Honours ``Retry-After`` first.  Otherwise, when the primary budget is gone
    (``x-ratelimit-remaining: 0``) it returns the time until
    ``x-ratelimit-reset``.  ``None`` means GitHub did not say, so the caller
    falls back to :data:`GITHUB_RATE_LIMIT_DEFAULT_COOLDOWN`.
    """
    headers = getattr(exc, "headers", None)
    if headers is None:
        return None
    retry_after = headers.get("Retry-After")
    if retry_after:
        try:
            return max(0.0, float(retry_after))
        except ValueError:
            pass
    remaining, reset = _ratelimit_headers(headers)
    # we stop a little before the budget is fully exhausted to account for
    # concurrent requests that may have already used up the remaining quota.
    if (remaining is not None) and (remaining < 4) and reset is not None:
        return max(0.0, reset - time.time())
    return None


def _is_rate_limited(code: int, parsed_response: Any) -> bool:
    """Whether a 403/429 is a rate limit (rather than a permissions error)."""
    if code == 429:
        return True
    if code != 403 or not isinstance(parsed_response, dict):
        return False
    message = parsed_response.get("message")
    return isinstance(message, str) and "rate limit" in message.lower()


@dataclass(frozen=True)
class DeviceCode:
    device_code: str
    user_code: str
    verification_uri: str
    interval: int
    expires_in: int


class GitHubRateLimiter:
    """Thread-safe request pacing and rate-limit pauses for one :class:`GitHubService`.

    Blob uploads run a few at a time on a thread pool, so this coordinates them:

    * :meth:`wait` blocks until a request may start - honouring any active pause
      (and, when configured, a minimum gap between request starts).
    * :meth:`pause_for` (GitHub said how long to wait) and :meth:`observe` hold
      every request back until a rate-limit window has passed, logging each time.
    * :meth:`pause_guessed` covers the case where GitHub gave *no* wait hint: it
      escalates through a small bounded ladder and then stays capped.

    A wait GitHub told us (``Retry-After`` / ``x-ratelimit-reset``) is
    authoritative and never escalates; only a hint-less rate limit grows, and
    then only up to the cap in :data:`GITHUB_RATE_LIMIT_GUESS_WAITS`.
    """

    def __init__(
        self,
        *,
        min_interval: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        epoch_clock: Callable[[], float] = time.time,
    ) -> None:
        self._interval = min_interval
        self._clock = clock
        self._sleeper = sleeper
        # ``x-ratelimit-reset`` is UTC epoch seconds, so convert it with this.
        self._epoch_clock = epoch_clock
        self._resume_at = 0.0
        self._next_start = 0.0
        #: How many *guessed* (hint-less) waits we have stacked up, for the
        #: bounded escalation in :meth:`pause_guessed`.
        self._guesses = 0
        self._lock = threading.Lock()

    @property
    def interval(self) -> float:
        """The current minimum gap (seconds) between request starts."""
        with self._lock:
            return self._interval

    def wait(self) -> None:
        """Block until this request may start (pacing plus any active pause)."""
        with self._lock:
            now = self._clock()
            start = max(now, self._resume_at, self._next_start)
            self._next_start = start + self._interval
            delay = start - now
        if delay > 0:
            self._sleeper(delay)

    def _hold_until(self, resume_at: float) -> bool:
        """Extend the pause to ``resume_at``; True when it actually lengthened it."""
        with self._lock:
            if resume_at <= self._resume_at:
                return False  # already paused at least this long
            self._resume_at = resume_at
            return True

    def _pause_and_log(self, seconds: float, message: str, *args: Any) -> float:
        """Apply a pause of ``seconds`` (never shortening it) and log once."""
        seconds = max(0.0, seconds)
        if self._hold_until(self._clock() + seconds):
            logger.warning(message, *args)
        return seconds

    def note_success(self) -> None:
        """A request got through, so the next *guessed* wait starts small again."""
        with self._lock:
            self._guesses = 0

    def pause_for(self, seconds: float, reason: str) -> float:
        """Hold every request for ``seconds`` and return the pause applied.

        Used when GitHub told us how long to wait (the ``Retry-After`` header or
        the ``x-ratelimit-reset`` window), so we sleep exactly that and then
        resume.  A rate-limit answer is authoritative, so it is *not* escalated:
        the wait is flat no matter how often it repeats, and the pacing is left
        alone.
        """
        return self._pause_and_log(
            seconds,
            "GitHub rate limit (%s); pausing uploads for %.0fs",
            reason,
            max(0.0, seconds),
        )

    def pause_guessed(self, reason: str) -> float:
        """Hold every request by a bounded, escalating amount when GitHub gave no hint.

        GitHub's docs suggest backing off exponentially when a secondary limit
        keeps failing, but a response with neither ``Retry-After`` nor
        ``x-ratelimit-reset`` leaves the wait to us.  We step through
        :data:`GITHUB_RATE_LIMIT_GUESS_WAITS` (a minute, then 90s, then two
        minutes) and cap there, so repeated guesses stay bounded rather than
        doubling forever.  A later success (:meth:`note_success`) starts the
        ladder over.
        """
        with self._lock:
            index = min(self._guesses, len(GITHUB_RATE_LIMIT_GUESS_WAITS) - 1)
            seconds = GITHUB_RATE_LIMIT_GUESS_WAITS[index]
            self._guesses += 1
        return self._pause_and_log(
            seconds,
            "GitHub rate limit (%s) with no Retry-After; pausing uploads for %.0fs "
            "(escalating, capped at %.0fs)",
            reason,
            seconds,
            GITHUB_RATE_LIMIT_GUESS_WAITS[-1],
        )

    def observe(self, remaining: int | None, reset: float | None) -> None:
        """Pause future requests when a response's ``x-ratelimit-*`` says so.

        GitHub's docs: the ``x-ratelimit-*`` response headers are authoritative,
        and once ``x-ratelimit-remaining`` is ``0`` no further request should be
        sent until ``x-ratelimit-reset`` (UTC epoch seconds).  Applying that as a
        pause *before* the next request goes out is what keeps a large publish
        under the limit instead of crashing into it; each (re)application logs a
        warning.  ``remaining``/``reset`` of ``None`` (missing headers) do
        nothing, and a non-zero ``remaining`` is ignored on purpose - the docs
        warn not to build logic on an exact remaining count.
        """
        if remaining is None or remaining > 0 or reset is None:
            return
        wait = reset - self._epoch_clock()
        if wait <= 0:
            return
        if self._hold_until(self._clock() + wait):
            logger.warning(
                "GitHub API rate limit exhausted (x-ratelimit-remaining = 0); pausing "
                "uploads for %.0fs until x-ratelimit-reset",
                wait,
            )


class GitHubService:
    """GitHub REST operations needed by the publishing commands."""

    api = "https://api.github.com"
    uploads_api = "https://uploads.github.com"
    api_version = "2026-03-10"

    def __init__(
        self,
        token: str | None = None,
        opener: Any = urllib.request.urlopen,
        refresh_token: str | None = None,
        client_id: str | None = None,
        on_token_refresh: Callable[[dict[str, Any]], None] | None = None,
        rate_limiter: GitHubRateLimiter | None = None,
    ) -> None:
        self.token = token
        self.opener = opener
        self.refresh_token = refresh_token
        self.client_id = client_id
        self.on_token_refresh = on_token_refresh
        #: Paces and backs off the requests this service makes.  Shared across the
        #: concurrent blob uploads so a rate limit slows the whole run, not one
        #: worker that then races the others back into the same limit.
        self.rate_limiter = rate_limiter or GitHubRateLimiter()
        #: The most recent token response applied, kept so callers can reconstruct
        #: the credential in effect after an automatic 401 refresh.
        self.last_token_response: dict[str, Any] | None = None
        self._refresh_lock = threading.Lock()

    @staticmethod
    def _json_response(response: Any) -> Any:
        body = response.read().decode("utf-8")
        # Some successful or conflict responses from GitHub, including an
        # already-enabled Pages site, have no response body.
        return json.loads(body) if body.strip() else {}

    @staticmethod
    def _safe_payload(payload: dict[str, Any] | None) -> dict[str, Any] | None:
        """Redact credentials and keep large blob bodies out of debug logs."""
        if payload is None:
            return None
        safe = dict(payload)
        if "content" in safe:
            content = safe["content"]
            safe["content"] = f"<redacted {len(content)} bytes>"
        return safe

    @classmethod
    def _safe_response(cls, value: Any) -> Any:
        """Redact authentication values before writing a response to debug logs."""
        if isinstance(value, dict):
            return {
                key: "<redacted>"
                if key in {"access_token", "device_code", "refresh_token", "token"}
                else cls._safe_response(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [cls._safe_response(item) for item in value]
        return value

    def _request(
        self,
        method: str,
        url: str,
        payload: dict[str, Any] | None = None,
        _retried_after_refresh: bool = False,
        *,
        raw_body_factory: Callable[[], tuple[Any, int, str]] | None = None,
        timeout: float | None = None,
        before_retry: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Make a GitHub request, backing off rate limits and retrying transient failures."""
        transient_attempts = 0
        rate_limit_attempts = 0
        while True:
            try:
                result = self._request_once(
                    method,
                    url,
                    payload,
                    _retried_after_refresh,
                    raw_body_factory=raw_body_factory,
                    timeout=timeout,
                )
            except GitHubSecondaryRateLimitError as exc:
                rate_limit_attempts += 1
                reason = f"{method} {url}"
                if exc.retry_after and exc.retry_after > 0:
                    # GitHub told us how long to wait (Retry-After, or the
                    # x-ratelimit-reset window): honour it exactly, flat.
                    self.rate_limiter.pause_for(exc.retry_after, reason)
                else:
                    # No hint at all, so the wait is ours to guess: grow through
                    # a small bounded ladder rather than doubling forever.
                    self.rate_limiter.pause_guessed(reason)
                if rate_limit_attempts >= GITHUB_RATE_LIMIT_ATTEMPTS:
                    logger.warning(
                        "GitHub is still rate limiting after %d waits: %s %s",
                        rate_limit_attempts,
                        method,
                        url,
                    )
                    raise GitHubSecondaryRateLimitError(
                        "GitHub is still rate limiting this account after "
                        f"{rate_limit_attempts} waits; wait a few minutes and "
                        "run 'sb publish github' again"
                    ) from exc
                # The retry waits out the pause: ``_request_once`` calls
                # ``rate_limiter.wait()`` before every request it sends.
            except (GitHubTimeoutError, GitHubTransientError) as exc:
                transient_attempts += 1
                if transient_attempts >= GITHUB_REQUEST_ATTEMPTS:
                    if isinstance(exc, GitHubTimeoutError):
                        logger.warning(
                            "GitHub request timed out after %d attempts: %s %s",
                            GITHUB_REQUEST_ATTEMPTS,
                            method,
                            url,
                        )
                    else:
                        logger.warning(
                            "GitHub request failed transiently after %d attempts: %s %s",
                            GITHUB_REQUEST_ATTEMPTS,
                            method,
                            url,
                        )
                    raise
                if isinstance(exc, GitHubTimeoutError):
                    logger.warning(
                        "GitHub request timed out; retrying (attempt %d/%d): %s %s",
                        transient_attempts + 1,
                        GITHUB_REQUEST_ATTEMPTS,
                        method,
                        url,
                    )
                else:
                    logger.warning(
                        "GitHub request failed transiently; retrying (attempt %d/%d): %s %s",
                        transient_attempts + 1,
                        GITHUB_REQUEST_ATTEMPTS,
                        method,
                        url,
                    )
                if before_retry is not None:
                    before_retry()
            else:
                # The request got through: a fresh burst starts the guessed-wait
                # ladder over again.
                self.rate_limiter.note_success()
                return result

    def _request_once(
        self,
        method: str,
        url: str,
        payload: dict[str, Any] | None = None,
        _retried_after_refresh: bool = False,
        *,
        raw_body_factory: Callable[[], tuple[Any, int, str]] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": self.api_version,
            "User-Agent": "starbash",
            "Content-Type": "application/json",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request_token = self.token
        opened_stream: Any = None
        if raw_body_factory is not None:
            opened_stream, content_length, content_type = raw_body_factory()
            headers["Content-Type"] = content_type
            headers["Content-Length"] = str(content_length)
            data: Any = opened_stream
        else:
            data = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        # Pace this request and honour any rate-limit cooldown before sending it.
        self.rate_limiter.wait()
        logger.debug("GitHub request: %s %s params=%r", method, url, self._safe_payload(payload))
        try:
            open_cm = (
                self.opener(request, timeout=timeout)
                if timeout is not None
                else self.opener(request)
            )
            with open_cm as response:
                result = self._json_response(response)
                logger.debug(
                    "GitHub response: %s %s status=%s body=%r",
                    method,
                    url,
                    response.status,
                    self._safe_response(result),
                )
                # The x-ratelimit-* headers are authoritative: if this response
                # used up the last request, pause before the next one goes out.
                self.rate_limiter.observe(*_ratelimit_headers(getattr(response, "headers", None)))
                return result
        except urllib.error.HTTPError as exc:
            response_body = exc.read().decode("utf-8", errors="replace")
            parsed_response: Any = None
            try:
                parsed_response = json.loads(response_body)
                response_body = repr(self._safe_response(parsed_response))
            except json.JSONDecodeError:
                response_body = response_body[:1000]
            logger.debug(
                "GitHub response: %s %s status=%s body=%r",
                method,
                url,
                exc.code,
                response_body,
            )
            # Honour the authoritative rate-limit headers even on an error: a
            # 403/429 may say exactly when the budget returns.
            self.rate_limiter.observe(*_ratelimit_headers(getattr(exc, "headers", None)))
            if exc.code in GITHUB_TRANSIENT_STATUS_CODES:
                raise GitHubTransientError(
                    f"GitHub API request failed transiently ({exc.code})"
                ) from exc
            if exc.code == 422 and isinstance(parsed_response, dict):
                message = parsed_response.get("message")
                if isinstance(message, str) and "timed out" in message.lower():
                    raise GitHubTimeoutError("GitHub request timed out") from exc
            if _is_rate_limited(exc.code, parsed_response):
                raise GitHubSecondaryRateLimitError(
                    "GitHub rate limit exceeded; slowing down",
                    retry_after=_rate_limit_retry_after(exc),
                ) from exc
            if exc.code == 404:
                raise GitHubError("GitHub resource was not found") from exc
            if exc.code == 401:
                if self.refresh_token and self.client_id and not _retried_after_refresh:
                    with self._refresh_lock:
                        if self.token == request_token:
                            refreshed = self.refresh_access_token(
                                self.client_id, self.refresh_token
                            )
                            self.apply_token_response(refreshed)
                    return self._request(
                        method,
                        url,
                        payload,
                        _retried_after_refresh=True,
                        raw_body_factory=raw_body_factory,
                        timeout=timeout,
                    )
                raise GitHubAuthenticationError(
                    "GitHub rejected the access token; run 'sb publish github --login' again"
                ) from exc
            if exc.code == 403:
                raise GitHubError(
                    "GitHub rejected the request; check the OAuth token's permissions "
                    "and whether the request is rate-limited"
                ) from exc
            if exc.code == 409:
                raise GitHubError(
                    "GitHub cannot use the repository's Git database because it is empty; "
                    "the repository needs an initial commit"
                ) from exc
            raise GitHubError(f"GitHub API request failed ({exc.code})") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            logger.debug("GitHub request failed: %s %s error=%r", method, url, exc)
            if isinstance(exc, TimeoutError) or (
                isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, TimeoutError)
            ):
                raise GitHubTimeoutError("GitHub request timed out") from exc
            raise GitHubError("Could not connect to GitHub") from exc
        finally:
            if opened_stream is not None and hasattr(opened_stream, "close"):
                opened_stream.close()

    def device_code(self, client_id: str, scope: str = "repo offline_access") -> DeviceCode:
        """Request a GitHub Device Flow code."""
        logger.debug("GitHub device-code request: client_id=%s scope=%s", client_id, scope)
        body = urllib.parse.urlencode({"client_id": client_id, "scope": scope}).encode()
        request = urllib.request.Request(
            "https://github.com/login/device/code",
            data=body,
            headers={
                "Accept": "application/json",
                "User-Agent": "starbash",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            method="POST",
        )
        try:
            with self.opener(request) as response:
                value = self._json_response(response)
                logger.debug(
                    "GitHub device-code response: status=%s body=%r",
                    response.status,
                    self._safe_response(value),
                )
        except (urllib.error.URLError, TimeoutError) as exc:
            raise GitHubError("Could not start GitHub authentication") from exc
        if "error" in value:
            raise GitHubError("GitHub refused the authentication request")
        return DeviceCode(
            value["device_code"],
            value["user_code"],
            value["verification_uri"],
            int(value.get("interval", 5)),
            int(value["expires_in"]),
        )

    def poll_device_token(
        self, device: DeviceCode, client_id: str, sleeper: Any = time.sleep
    ) -> dict[str, Any]:
        """Poll until the user authorizes or GitHub returns a terminal error."""
        deadline = time.monotonic() + device.expires_in
        interval = device.interval
        while time.monotonic() < deadline:
            body = urllib.parse.urlencode(
                {
                    "client_id": client_id,
                    "device_code": device.device_code,
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                }
            ).encode()
            request = urllib.request.Request(
                "https://github.com/login/oauth/access_token",
                data=body,
                headers={
                    "Accept": "application/json",
                    "User-Agent": "starbash",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                method="POST",
            )
            try:
                with self.opener(request) as response:
                    value = self._json_response(response)
                    logger.debug(
                        "GitHub token response: status=%s body=%r",
                        response.status,
                        self._safe_response(value),
                    )
            except (urllib.error.URLError, TimeoutError) as exc:
                logger.debug("GitHub token request failed: %r", exc)
                raise GitHubError("Could not complete GitHub authentication") from exc
            if value.get("access_token"):
                return value
            error = value.get("error")
            if error == "authorization_pending":
                sleeper(interval)
                continue
            if error == "slow_down":
                interval += 5
                sleeper(interval)
                continue
            if error in {"expired_token", "access_denied"}:
                raise GitHubError("GitHub authentication was not completed")
            raise GitHubError("GitHub returned an unexpected authentication response")
        raise GitHubError("GitHub authentication timed out")

    def refresh_access_token(self, client_id: str, refresh_token: str) -> dict[str, Any]:
        """Rotate an expired access/refresh-token pair."""
        body = urllib.parse.urlencode(
            {
                "client_id": client_id,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            }
        ).encode()
        request = urllib.request.Request(
            "https://github.com/login/oauth/access_token",
            data=body,
            headers={
                "Accept": "application/json",
                "User-Agent": "starbash",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            method="POST",
        )
        try:
            with self.opener(request) as response:
                value = self._json_response(response)
                logger.debug(
                    "GitHub token refresh response: status=%s body=%r",
                    response.status,
                    self._safe_response(value),
                )
        except (urllib.error.URLError, TimeoutError) as exc:
            raise GitHubError("Could not refresh GitHub authentication") from exc
        if value.get("access_token"):
            return value
        if value.get("error") == "bad_refresh_token":
            raise GitHubError(
                "The GitHub refresh token has expired; run 'sb publish github --login' again"
            )
        logger.warning(
            "GitHub token refresh returned an unexpected response: %r",
            self._safe_response(value),
        )
        raise GitHubError("GitHub returned an unexpected token refresh response")

    def apply_token_response(self, value: dict[str, Any]) -> None:
        """Replace the in-memory token and persist the rotated credentials.

        The raw response is remembered so a caller can reconstruct the credential
        that an automatic 401 refresh put in effect (see ``refresh_if_needed``).
        """
        self.last_token_response = value
        self.token = str(value["access_token"])
        self.refresh_token = (
            str(value["refresh_token"]) if value.get("refresh_token") else self.refresh_token
        )
        if self.on_token_refresh:
            self.on_token_refresh(value)

    def user(self) -> dict[str, Any]:
        return self._request("GET", f"{self.api}/user")

    def user_installations(self) -> list[dict[str, Any]]:
        """Return GitHub App installations visible to the authenticated user."""
        result = self._request("GET", f"{self.api}/user/installations?per_page=100")
        installations = result.get("installations", [])
        return [installation for installation in installations if isinstance(installation, dict)]

    def app_is_installed(self, app_slug: str) -> bool:
        """Return whether the authenticated user has installed the named GitHub App."""
        return any(
            installation.get("app_slug") == app_slug for installation in self.user_installations()
        )

    def repository(self, owner: str, name: str) -> dict[str, Any] | None:
        try:
            return self._request("GET", f"{self.api}/repos/{owner}/{name}")
        except GitHubError as exc:
            if str(exc) == "GitHub resource was not found":
                return None
            raise

    def branch_exists(self, owner: str, name: str, branch: str) -> bool:
        """Return whether a branch ref exists, rather than using repository size."""
        try:
            self._request("GET", f"{self.api}/repos/{owner}/{name}/git/ref/heads/{branch}")
        except GitHubError as exc:
            if str(exc) in {
                "GitHub resource was not found",
                "GitHub cannot use the repository's Git database because it is empty; the repository needs an initial commit",
            }:
                return False
            raise
        return True

    def create_repository(self, name: str) -> dict[str, Any]:
        return self._request(
            "POST",
            f"{self.api}/user/repos",
            {
                "name": name,
                # note: markdown is not supported in the description field
                "description": "(mostly) automatic (beta) image workflows by Starbash",
                "private": False,
                # we want to make main ourselves
                "auto_init": False,
            },
        )

    def bootstrap_repository(
        self, owner: str, name: str, pages_url: str, github_username: str
    ) -> dict[str, Any]:
        """Create an initial commit for an existing empty repository."""
        readme = resources.files("starbash").joinpath("templates/report/README.md.jinja")
        template = Environment().from_string(readme.read_text())
        rendered = template.render(
            pages_url=pages_url,
            github_username=github_username,
            repository_url=f"https://github.com/{owner}/{name}",
            repository_tree_url=f"https://github.com/{owner}/{name}/tree/gh-pages",
        )
        content = base64.b64encode(rendered.encode("utf-8")).decode("ascii")
        return self._request(
            "PUT",
            f"{self.api}/repos/{owner}/{name}/contents/README.md",
            {"message": "Initialize Starbash publishing repository", "content": content},
        )

    def create_blob(self, owner: str, name: str, content: bytes) -> str:
        """Create a Git blob."""
        if len(content) > GITHUB_MAX_BLOB_BYTES:
            size_mib = len(content) / (1024 * 1024)
            raise GitHubError(
                f"File is too large for GitHub's Git blob API ({size_mib:.1f} MiB > 95 MiB); "
                "large export archives must be uploaded as GitHub Release assets"
            )
        encoded = base64.b64encode(content).decode("ascii")
        url = f"{self.api}/repos/{owner}/{name}/git/blobs"
        payload = {"content": encoded, "encoding": "base64"}
        return str(self._request("POST", url, payload)["sha"])

    def get_tree(
        self, owner: str, name: str, tree_sha: str, *, recursive: bool = False
    ) -> dict[str, Any] | None:
        """Return a Git tree by SHA or branch/tag ref, or ``None`` when not found."""
        query = "?recursive=1" if recursive else ""
        url = f"{self.api}/repos/{owner}/{name}/git/trees/{urllib.parse.quote(tree_sha, safe='')}{query}"
        try:
            return self._request("GET", url)
        except GitHubError as exc:
            if str(exc) in {
                "GitHub resource was not found",
                "GitHub cannot use the repository's Git database because it is empty; the repository needs an initial commit",
            }:
                return None
            raise

    def get_release_by_tag(self, owner: str, name: str, tag: str) -> dict[str, Any] | None:
        """Return the GitHub Release for ``tag``, or ``None`` if it does not exist."""
        url = f"{self.api}/repos/{owner}/{name}/releases/tags/{urllib.parse.quote(tag, safe='')}"
        try:
            return self._request("GET", url)
        except GitHubError as exc:
            if str(exc) == "GitHub resource was not found":
                return None
            raise

    def create_release(
        self,
        owner: str,
        name: str,
        tag_name: str,
        *,
        target_commitish: str = "main",
        release_name: str | None = None,
        body: str = "",
    ) -> dict[str, Any]:
        """Create a GitHub Release (and its underlying tag if missing)."""
        return self._request(
            "POST",
            f"{self.api}/repos/{owner}/{name}/releases",
            {
                "tag_name": tag_name,
                "target_commitish": target_commitish,
                "name": release_name or tag_name,
                "body": body,
                "draft": False,
                "prerelease": False,
            },
        )

    def ensure_release(
        self,
        owner: str,
        name: str,
        tag_name: str,
        *,
        target_commitish: str = "main",
        release_name: str | None = None,
        body: str = "",
    ) -> dict[str, Any]:
        """Fetch an existing Release for ``tag_name`` or create it if absent."""
        existing = self.get_release_by_tag(owner, name, tag_name)
        if existing is not None:
            return existing
        return self.create_release(
            owner,
            name,
            tag_name,
            target_commitish=target_commitish,
            release_name=release_name,
            body=body,
        )

    def list_release_assets(self, owner: str, name: str, release_id: int) -> list[dict[str, Any]]:
        """List assets currently attached to ``release_id``."""
        url = f"{self.api}/repos/{owner}/{name}/releases/{release_id}/assets?per_page=100"
        result = self._request("GET", url)
        if isinstance(result, list):
            return [a for a in result if isinstance(a, dict)]
        return []

    def delete_release_asset(self, owner: str, name: str, asset_id: int) -> None:
        """Delete an existing (or partial ``starter``) release asset."""
        url = f"{self.api}/repos/{owner}/{name}/releases/assets/{asset_id}"
        try:
            self._request("DELETE", url)
        except GitHubError as exc:
            if str(exc) == "GitHub resource was not found":
                return
            raise

    def upload_release_asset(
        self,
        owner: str,
        name: str,
        release_id: int,
        asset_name: str,
        file_path: Path,
        *,
        content_type: str = "application/zip",
        timeout: float = GITHUB_UPLOAD_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        """Stream-upload ``file_path`` as ``asset_name`` on ``release_id``.

        Before any transient retry, cleans up any partial ``starter`` asset with
        the same name so a retry never hits HTTP 422 on duplicate asset names.
        """
        encoded_name = urllib.parse.quote(asset_name, safe="")
        url = (
            f"{self.uploads_api}/repos/{owner}/{name}/releases/{release_id}/assets"
            f"?name={encoded_name}"
        )
        size = file_path.stat().st_size

        def _cleanup_starter() -> None:
            try:
                for asset in self.list_release_assets(owner, name, release_id):
                    if asset.get("name") == asset_name and asset.get("state") == "starter":
                        asset_id = asset.get("id")
                        if isinstance(asset_id, int):
                            self.delete_release_asset(owner, name, asset_id)
            except GitHubError:
                pass

        return self._request(
            "POST",
            url,
            raw_body_factory=lambda: (file_path.open("rb"), size, content_type),
            timeout=timeout,
            before_retry=_cleanup_starter,
        )

    def create_tree(self, owner: str, name: str, entries: list[dict[str, str]]) -> str:
        return str(
            self._request("POST", f"{self.api}/repos/{owner}/{name}/git/trees", {"tree": entries})[
                "sha"
            ]
        )

    def create_commit(self, owner: str, name: str, message: str, tree: str) -> str:
        return str(
            self._request(
                "POST",
                f"{self.api}/repos/{owner}/{name}/git/commits",
                {"message": message, "tree": tree},
            )["sha"]
        )

    def update_branch(self, owner: str, name: str, commit: str) -> None:
        url = f"{self.api}/repos/{owner}/{name}/git/refs/heads/gh-pages"
        try:
            self._request("PATCH", url, {"sha": commit, "force": True})
        except GitHubError as exc:
            if str(exc) not in {
                "GitHub resource was not found",
                "GitHub API request failed (422)",
            }:
                raise
            self._request(
                "POST",
                f"{self.api}/repos/{owner}/{name}/git/refs",
                {"ref": "refs/heads/gh-pages", "sha": commit},
            )

    def configure_pages(self, owner: str, name: str) -> dict[str, Any]:
        payload = {"source": {"branch": "gh-pages", "path": "/"}}
        url = f"{self.api}/repos/{owner}/{name}/pages"
        for attempt in range(3):
            try:
                return self._request("PUT", url, payload)
            except GitHubError as exc:
                if str(exc) in {
                    "GitHub API request failed (409)",
                    "GitHub API request failed (422)",
                }:
                    logger.info("GitHub Pages is already enabled; continuing with deployment wait.")
                    return {"status": "already-enabled"}
                if str(exc) != "GitHub resource was not found" or attempt == 2:
                    raise
                logger.info(
                    "GitHub Pages configuration is not ready yet; retrying in 5 seconds (%d/3).",
                    attempt + 2,
                )
                time.sleep(5)
        raise AssertionError("GitHub Pages configuration retry loop did not return")
