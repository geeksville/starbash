"""Tests for the GitHub publishing API client."""

import json
import urllib.error
import urllib.parse
from email.message import Message

import pytest

from starbash.publish.github_service import (
    GITHUB_RATE_LIMIT_ATTEMPTS,
    GITHUB_RATE_LIMIT_DEFAULT_COOLDOWN,
    GitHubAuthenticationError,
    GitHubError,
    GitHubRateLimiter,
    GitHubSecondaryRateLimitError,
    GitHubService,
)


class FakeResponse:
    """Minimal response object accepted by ``GitHubService``."""

    status = 200

    def __init__(self, body: dict, headers: dict[str, str] | None = None) -> None:
        self.body = json.dumps(body).encode()
        message = Message()
        for key, value in (headers or {}).items():
            message[key] = value
        self.headers = message

    def __enter__(self):
        return self

    def __exit__(self, *args) -> bool:
        return False

    def read(self) -> bytes:
        return self.body


class ErrorResponse:
    """Context manager response used to raise an HTTP error from an opener."""

    def __init__(self, code: int, body: dict) -> None:
        self.code = code
        self.body = json.dumps(body).encode()

    def read(self) -> bytes:
        return self.body


def http_error(
    code: int, body: dict, headers: dict[str, str] | None = None
) -> urllib.error.HTTPError:
    """Create an HTTP error with a response body (and optional response headers)."""
    message = Message()
    for key, value in (headers or {}).items():
        message[key] = value
    error = urllib.error.HTTPError(
        "https://api.github.com/user",
        code,
        "error",
        hdrs=message,
        fp=None,
    )
    error.read = lambda: json.dumps(body).encode()  # type: ignore[method-assign]
    return error


def test_app_is_installed_checks_app_slug():
    requests = []

    def opener(request):
        requests.append(request)
        return FakeResponse(
            {
                "installations": [
                    {"app_slug": "another-app"},
                    {"app_slug": "geeksville-starbash"},
                ]
            }
        )

    service = GitHubService("token", opener=opener)

    assert service.app_is_installed("geeksville-starbash") is True
    assert requests[0].full_url == ("https://api.github.com/user/installations?per_page=100")


def test_app_is_installed_is_false_when_app_is_missing():
    service = GitHubService(
        "token",
        opener=lambda request: FakeResponse({"installations": []}),
    )

    assert service.app_is_installed("geeksville-starbash") is False


def test_poll_device_token_returns_refresh_metadata():
    service = GitHubService(
        opener=lambda request: FakeResponse(
            {
                "access_token": "new-access",
                "refresh_token": "new-refresh",
                "expires_in": 28800,
                "refresh_token_expires_in": 15897600,
                "token_type": "bearer",
            }
        )
    )

    result = service.poll_device_token(
        type("Device", (), {"device_code": "device", "expires_in": 1, "interval": 0})(),  # pyright: ignore[reportArgumentType]
        "client",
        sleeper=lambda interval: None,
    )

    assert result["access_token"] == "new-access"
    assert result["refresh_token"] == "new-refresh"


def test_refresh_access_token_sends_rotating_refresh_token():
    requests = []

    def opener(request):
        requests.append(request)
        return FakeResponse(
            {
                "access_token": "new-access",
                "refresh_token": "rotated-refresh",
                "expires_in": 28800,
            }
        )

    service = GitHubService(opener=opener)
    result = service.refresh_access_token("client", "old-refresh")

    assert result["access_token"] == "new-access"
    assert urllib.parse.parse_qs(requests[0].data.decode()) == {
        "client_id": ["client"],
        "grant_type": ["refresh_token"],
        "refresh_token": ["old-refresh"],
    }


def test_refresh_access_token_logs_unexpected_response_without_credentials(caplog):
    service = GitHubService(
        opener=lambda request: FakeResponse(
            {
                "error": "incorrect_client_credentials",
                "error_description": "The client credentials are invalid",
                "refresh_token": "secret-refresh-token",
            }
        )
    )

    with pytest.raises(GitHubError, match="unexpected token refresh response"):
        service.refresh_access_token("client", "old-refresh")

    assert "incorrect_client_credentials" in caplog.text
    assert "The client credentials are invalid" in caplog.text
    assert "<redacted>" in caplog.text
    assert "secret-refresh-token" not in caplog.text


def test_request_refreshes_once_after_401_and_persists_new_token():
    calls = 0
    refreshed = []

    def opener(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise http_error(401, {"message": "Bad credentials"})
        return FakeResponse({"login": "owner"})

    service = GitHubService(
        "old-access",
        refresh_token="old-refresh",
        client_id="client",
        opener=opener,
        on_token_refresh=refreshed.append,
    )
    service.refresh_access_token = lambda client_id, refresh_token: {
        "access_token": "new-access",
        "refresh_token": "new-refresh",
        "expires_in": 28800,
    }

    assert service.user() == {"login": "owner"}
    assert service.token == "new-access"
    assert service.refresh_token == "new-refresh"
    assert refreshed == [
        {
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expires_in": 28800,
        }
    ]
    assert calls == 2


def test_request_raises_authentication_error_after_refresh_retry_fails():
    def opener(request):
        raise http_error(401, {"message": "Bad credentials"})

    service = GitHubService("access", opener=opener)

    with pytest.raises(GitHubAuthenticationError, match="publish github --login"):
        service.user()


def test_create_blob_retries_timeouts_up_to_three_attempts(caplog):
    """GitHub calls retry transient timeouts and warn about each retry."""
    attempts = 0

    def opener(request):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise TimeoutError("timed out")
        return FakeResponse({"sha": "blob-sha"})

    service = GitHubService(opener=opener)

    with caplog.at_level("WARNING"):
        assert service.create_blob("owner", "repo", b"content") == "blob-sha"

    assert attempts == 3
    assert caplog.messages == [
        "GitHub request timed out; retrying (attempt 2/3): POST "
        "https://api.github.com/repos/owner/repo/git/blobs",
        "GitHub request timed out; retrying (attempt 3/3): POST "
        "https://api.github.com/repos/owner/repo/git/blobs",
    ]


def test_create_blob_stops_after_three_timeouts(caplog):
    """GitHub calls stop retrying after three timed-out attempts."""
    attempts = 0

    def opener(request):
        nonlocal attempts
        attempts += 1
        raise TimeoutError("timed out")

    service = GitHubService(opener=opener)

    with caplog.at_level("WARNING"), pytest.raises(GitHubError, match="timed out"):
        service.create_blob("owner", "repo", b"content")

    assert attempts == 3
    assert caplog.messages[-1] == (
        "GitHub request timed out after 3 attempts: POST "
        "https://api.github.com/repos/owner/repo/git/blobs"
    )


def test_create_blob_retries_transient_gateway_errors(caplog):
    """Blob uploads retry temporary gateway failures such as HTTP 502."""
    attempts = 0

    def opener(request):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise http_error(502, {"message": "Bad Gateway"})
        return FakeResponse({"sha": "blob-sha"})

    service = GitHubService(opener=opener)

    with caplog.at_level("WARNING"):
        assert service.create_blob("owner", "repo", b"content") == "blob-sha"

    assert attempts == 3
    assert caplog.messages == [
        "GitHub request failed transiently; retrying (attempt 2/3): POST "
        "https://api.github.com/repos/owner/repo/git/blobs",
        "GitHub request failed transiently; retrying (attempt 3/3): POST "
        "https://api.github.com/repos/owner/repo/git/blobs",
    ]


def test_create_tree_retries_github_timeout_responses(caplog):
    """GitHub timeout responses are retried for tree creation too."""
    attempts = 0

    def opener(request):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise http_error(
                422,
                {"message": "Sorry, your request timed out. It's likely too large."},
            )
        return FakeResponse({"sha": "tree-sha"})

    service = GitHubService(opener=opener)

    with caplog.at_level("WARNING"):
        assert service.create_tree("owner", "repo", []) == "tree-sha"

    assert attempts == 3
    assert len(caplog.records) == 2


# --- rate limits (secondary rate limit back-off / throttling) ----------------


class FakeClock:
    """A monotonic clock whose ``sleep`` advances it, so back-off is instant."""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def _limiter() -> tuple[GitHubRateLimiter, FakeClock]:
    clock = FakeClock()
    return GitHubRateLimiter(clock=clock, sleeper=clock.sleep), clock


def test_rate_limiter_paces_request_starts():
    """Consecutive requests are spaced by the current interval."""
    clock = FakeClock(start=100.0)
    limiter = GitHubRateLimiter(min_interval=2.0, clock=clock, sleeper=clock.sleep)

    limiter.wait()  # first request goes straight out
    assert clock.slept == []
    limiter.wait()  # the second waits for its slot
    assert clock.slept == [2.0]


def test_rate_limiter_wait_honours_a_pause():
    """After a rate-limit pause, the next request waits it out."""
    limiter, clock = _limiter()

    limiter.pause_for(5.0, "POST https://api.github.com/x")
    limiter.wait()

    assert clock.slept == [5.0]


def test_rate_limiter_does_not_grow_the_pause():
    """A rate-limit answer is authoritative: the wait is not doubled."""
    limiter, clock = _limiter()

    assert limiter.pause_for(2.0, "POST url") == 2.0
    limiter.wait()
    assert clock.slept == [2.0]

    # A second pause of the same length waits the same again, not 2x.
    assert limiter.pause_for(2.0, "POST url") == 2.0
    limiter.wait()
    assert clock.slept == [2.0, 2.0]


def test_rate_limiter_guessed_waits_escalate_then_cap():
    """With no wait hint the pause grows 60 -> 90 -> 120, then stays capped."""
    limiter, _clock = _limiter()

    waits = [limiter.pause_guessed("POST url") for _ in range(5)]

    assert waits == [60.0, 90.0, 120.0, 120.0, 120.0]


def test_rate_limiter_guesses_reset_after_a_success():
    """A request that gets through starts the guessed ladder over."""
    limiter, _clock = _limiter()

    assert limiter.pause_guessed("x") == 60.0
    assert limiter.pause_guessed("x") == 90.0
    limiter.note_success()
    assert limiter.pause_guessed("x") == 60.0


def test_secondary_rate_limit_waits_then_retries(caplog):
    """A 403 secondary-rate-limit response is retried after the default wait."""
    limiter, clock = _limiter()
    attempts = 0

    def opener(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise http_error(
                403, {"message": "You have exceeded a secondary rate limit. Please wait."}
            )
        return FakeResponse({"sha": "blob-sha"})

    service = GitHubService(opener=opener, rate_limiter=limiter)

    with caplog.at_level("WARNING"):
        assert service.create_blob("owner", "repo", b"content") == "blob-sha"

    assert attempts == 2
    # No Retry-After header, so the documented one-minute default applies -
    # exactly once (not doubled).
    assert clock.slept == [GITHUB_RATE_LIMIT_DEFAULT_COOLDOWN]
    assert any("pausing uploads" in message for message in caplog.messages)


def test_retry_after_header_sets_the_back_off(caplog):
    """A ``Retry-After`` header is honoured instead of the one-minute default."""
    limiter, clock = _limiter()
    attempts = 0

    def opener(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise http_error(
                429, {"message": "API rate limit exceeded"}, headers={"Retry-After": "7"}
            )
        return FakeResponse({"sha": "blob-sha"})

    service = GitHubService(opener=opener, rate_limiter=limiter)
    assert service.create_blob("owner", "repo", b"content") == "blob-sha"

    assert clock.slept and clock.slept[0] == 7.0


def test_rate_limit_with_a_hint_is_not_escalated():
    """A Retry-After is honoured exactly and never grows, however often it repeats."""
    limiter, clock = _limiter()
    calls = 0

    def opener(request):
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise http_error(
                429, {"message": "API rate limit exceeded"}, headers={"Retry-After": "5"}
            )
        return FakeResponse({"sha": "blob-sha"})

    service = GitHubService(opener=opener, rate_limiter=limiter)
    assert service.create_blob("owner", "repo", b"content") == "blob-sha"

    # Both waits are exactly the hint - no doubling of the second one.
    assert clock.slept == [5.0, 5.0]


def test_rate_limit_gives_up_after_the_budget(caplog):
    """GitHub's advice: wait a few times (bounded), then fail rather than hammer."""
    limiter, clock = _limiter()
    attempts = 0

    def opener(request):
        nonlocal attempts
        attempts += 1
        raise http_error(403, {"message": "You have exceeded a secondary rate limit. Please wait."})

    service = GitHubService(opener=opener, rate_limiter=limiter)

    with caplog.at_level("WARNING"), pytest.raises(GitHubSecondaryRateLimitError):
        service.create_blob("owner", "repo", b"content")

    assert attempts == GITHUB_RATE_LIMIT_ATTEMPTS
    # Each hint-less hit escalates 60 -> 90 -> 120 and then stays capped at 120.
    assert clock.slept == [60.0, 90.0, 120.0, 120.0]
    assert any("still rate limiting" in message for message in caplog.messages)


def test_forbidden_without_a_rate_limit_message_is_not_throttled():
    """An ordinary 403 (a permissions problem) must not trigger a pause."""
    limiter, clock = _limiter()

    def opener(request):
        raise http_error(403, {"message": "Resource not accessible by integration"})

    service = GitHubService(opener=opener, rate_limiter=limiter)

    with pytest.raises(GitHubError, match="permissions"):
        service.create_blob("owner", "repo", b"content")

    assert clock.slept == []


# --- proactive pacing from the x-ratelimit-* response headers ----------------


def test_rate_limiter_observe_pauses_until_reset():
    """``x-ratelimit-remaining = 0`` holds the next request until the reset time."""
    clock = FakeClock()
    limiter = GitHubRateLimiter(clock=clock, sleeper=clock.sleep, epoch_clock=lambda: 1000.0)

    limiter.observe(0, 1030.0)
    limiter.wait()

    assert clock.slept == [30.0]


# --- Git trees & Releases (for blob diffing and large fat export archives) ----


def test_create_blob_rejects_oversized_payload():
    """create_blob fails locally before hitting GitHub's 422 blob limit."""
    from starbash.publish.github_service import GITHUB_MAX_BLOB_BYTES

    service = GitHubService("tok")
    with pytest.raises(GitHubError, match="Release assets"):
        service.create_blob("owner", "repo", b"x" * (GITHUB_MAX_BLOB_BYTES + 1))


def test_get_tree_handles_200_and_404():
    """get_tree requests recursive=1 and returns None when branch does not exist."""
    seen_urls: list[str] = []

    def opener(request):
        seen_urls.append(request.full_url)
        if request.full_url.endswith("missing?recursive=1"):
            raise http_error(404, {"message": "Not Found"})
        return FakeResponse({"sha": "t1", "tree": [{"path": "a.md", "type": "blob", "sha": "s1"}]})

    service = GitHubService("tok", opener=opener)
    tree = service.get_tree("owner", "repo", "gh-pages", recursive=True)
    assert tree is not None and tree["tree"][0]["sha"] == "s1"
    assert service.get_tree("owner", "repo", "missing", recursive=True) is None
    assert seen_urls[0].endswith("/git/trees/gh-pages?recursive=1")


def test_ensure_release_creates_when_missing():
    """ensure_release GETs the tag and POSTs a new release when GitHub returns 404."""
    calls: list[tuple[str, str]] = []

    def opener(request):
        calls.append((request.get_method(), request.full_url))
        if request.get_method() == "GET":
            raise http_error(404, {"message": "Not Found"})
        return FakeResponse({"id": 42, "tag_name": "exports", "assets": []})

    service = GitHubService("tok", opener=opener)
    rel = service.ensure_release("owner", "repo", "exports", release_name="Exports")
    assert rel["id"] == 42
    assert calls == [
        ("GET", "https://api.github.com/repos/owner/repo/releases/tags/exports"),
        ("POST", "https://api.github.com/repos/owner/repo/releases"),
    ]


def test_upload_release_asset_streams_binary_and_cleans_starter_on_retry(tmp_path):
    """Streaming upload sends raw binary with Content-Length and deletes starter on 502 retry."""
    zip_path = tmp_path / "m42-export.zip"
    payload = b"PK\x03\x04fake-zip-payload"
    zip_path.write_bytes(payload)

    attempts = 0
    seen_requests: list[tuple[str, str, dict[str, str], bytes | None]] = []

    def opener(request, timeout=None):
        nonlocal attempts
        method = request.get_method()
        headers = {k.lower(): v for k, v in request.header_items()}
        body = request.data.read() if hasattr(request.data, "read") else request.data
        seen_requests.append((method, request.full_url, headers, body))

        if "uploads.github.com" in request.full_url:
            attempts += 1
            if attempts == 1:
                raise http_error(502, {"message": "Bad Gateway"})
            return FakeResponse({"id": 99, "name": "m42-export.zip", "state": "uploaded"})
        if method == "GET" and request.full_url.endswith("/releases/42/assets?per_page=100"):
            return FakeResponse(
                [{"id": 77, "name": "m42-export.zip", "state": "starter"}]  # type: ignore[arg-type]
            )
        if method == "DELETE" and request.full_url.endswith("/releases/assets/77"):
            return FakeResponse({})
        raise AssertionError(f"Unexpected request: {method} {request.full_url}")

    service = GitHubService("tok", opener=opener)
    uploaded = service.upload_release_asset("owner", "repo", 42, "m42-export.zip", zip_path)

    assert uploaded["id"] == 99
    assert attempts == 2
    assert any(
        m == "DELETE" and url.endswith("/releases/assets/77") for m, url, _, _ in seen_requests
    )
    upload_reqs = [r for r in seen_requests if "uploads.github.com" in r[1]]
    assert len(upload_reqs) == 2
    _, url, headers, body = upload_reqs[-1]
    assert url.endswith("/repos/owner/repo/releases/42/assets?name=m42-export.zip")
    assert headers["content-type"] == "application/zip"
    assert headers["content-length"] == str(len(payload))
    assert body == payload


def test_rate_limiter_observe_ignores_a_nonzero_remaining():
    """The docs warn against logic built on an exact remaining count."""
    clock = FakeClock()
    limiter = GitHubRateLimiter(clock=clock, sleeper=clock.sleep, epoch_clock=lambda: 1000.0)

    limiter.observe(1, 1030.0)
    limiter.observe(None, None)
    limiter.wait()

    assert clock.slept == []


def test_rate_limiter_observe_ignores_a_reset_in_the_past():
    """A reset epoch that has already passed is not a reason to wait."""
    clock = FakeClock()
    limiter = GitHubRateLimiter(clock=clock, sleeper=clock.sleep, epoch_clock=lambda: 2000.0)

    limiter.observe(0, 1900.0)
    limiter.wait()

    assert clock.slept == []


def test_service_pauses_after_remaining_reaches_zero(caplog):
    """Once a response reports the budget is gone, the next upload waits it out."""
    clock = FakeClock()
    limiter = GitHubRateLimiter(clock=clock, sleeper=clock.sleep, epoch_clock=lambda: 10_000.0)
    calls = 0

    def opener(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return FakeResponse(
                {"sha": "blob-sha"},
                headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "10045"},
            )
        return FakeResponse({"sha": "blob-sha"})

    service = GitHubService(opener=opener, rate_limiter=limiter)

    with caplog.at_level("WARNING"):
        assert service.create_blob("owner", "repo", b"one") == "blob-sha"
        assert service.create_blob("owner", "repo", b"two") == "blob-sha"

    assert calls == 2
    # The second upload waited out the remaining window (10045 - 10000 = 45s).
    assert clock.slept and clock.slept[0] == 45.0
    assert any("rate limit exhausted" in message for message in caplog.messages)
