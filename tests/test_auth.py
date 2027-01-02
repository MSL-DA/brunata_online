"""Tests for BrunataAuth, the Keycloak login."""

import asyncio
import time

import pytest

from custom_components.brunata.api import (
    BrunataApiError,
    BrunataAuthError,
)
from custom_components.brunata.api.const import (
    AUTHORIZE_URL,
    CLIENT_ID,
    REDIRECT_URI,
    TOKEN_URL,
)
from custom_components.brunata.api.auth import BrunataAuth

LOGIN_FORM_HTML = (
    '<html><body><form id="kc-form-login" onsubmit="return true;" '
    'action="https://online.brunata.com/iam/login-actions/authenticate?'
    'session_code=abc&amp;execution=def" method="post">'
    '<input name="username"><input name="password"></form></body></html>'
)

# Access token lifetime. Measured from a live log: between 46 and 104 minutes.
TOKEN_LIFETIME_SECONDS = 3600

TOKEN_RESPONSE = {
    "access_token": "new-access-token",
    "refresh_token": "new-refresh-token",
    "token_type": "Bearer",
    "expires_in": TOKEN_LIFETIME_SECONDS,
}


class FakeResponse:
    """Minimal stand-in for an httpx.Response."""

    def __init__(self, *, url="", text="", status_code=200, headers=None, json_data=None):
        self.url = url
        self.text = text
        self.status_code = status_code
        self.headers = headers or {}
        self._json_data = json_data

    def json(self):
        return self._json_data


class FakeCookies:
    def __init__(self):
        self.cleared = False

    def clear(self):
        self.cleared = True


class FakeHttpClient:
    """Stand-in for the httpx.AsyncClient the API layer holds."""

    def __init__(self, *, authorize=None, form_post=None, token_posts=None):
        self.cookies = FakeCookies()
        self.requests = []
        self.closed = False
        self._authorize = authorize
        self._form_post = form_post
        self._token_posts = list(token_posts or [])

    async def request(self, method, url, **kwargs):
        self.requests.append((method, url, kwargs.get("data")))
        if method == "GET":
            assert self._authorize is not None, "unexpected authorize request"
            return self._authorize
        if url == TOKEN_URL:
            assert self._token_posts, "unexpected token request"
            return self._token_posts.pop(0)
        assert self._form_post is not None, "unexpected credential POST"
        return self._form_post

    async def aclose(self):
        self.closed = True

    def request_methods(self):
        return [
            f"{m} {'token' if url == TOKEN_URL else 'other'}"
            for m, url, _ in self.requests
        ]


def make_auth(http, *, access_token=None, refresh_token=None, expires_at=0.0):
    """Build a BrunataAuth wired to a fake HTTP client."""
    auth = BrunataAuth("user@example.com", "s3cret", http)
    auth._access_token = access_token
    auth._token_type = "Bearer"
    auth._refresh_token = refresh_token
    auth._expires_at = expires_at
    return auth


def _authorize_with_form():
    return FakeResponse(url=f"{AUTHORIZE_URL}?client_id={CLIENT_ID}", text=LOGIN_FORM_HTML)


def _authorize_with_sso_redirect(code="sso-code"):
    """Keycloak short-circuits straight to the redirect URI when SSO is live."""
    return FakeResponse(url=f"{REDIRECT_URI}?code={code}&state=xyz", text="")


def _successful_form_post(code="form-code"):
    return FakeResponse(
        status_code=302, headers={"Location": f"{REDIRECT_URI}?code={code}"}
    )


def _token_ok(payload=None):
    return FakeResponse(json_data=payload or dict(TOKEN_RESPONSE))


async def test_usable_token_skips_the_network_entirely():
    """async_ensure_token() is called before every request; without the reuse
    check each one would trigger a full browser login."""
    http = FakeHttpClient()
    auth = make_auth(http, access_token="still-good", expires_at=time.time() + 300)

    await auth.async_ensure_token()
    assert http.requests == []


async def test_the_authorization_header_carries_the_token_type_keycloak_sent():
    """The header pairs the token with its type, and the type is not a constant."""
    http = FakeHttpClient()
    auth = make_auth(http, access_token="still-good", expires_at=time.time() + 300)
    auth._token_type = "DPoP"

    assert await auth.async_authorization() == "DPoP still-good"
    # The token was usable, so the header cost no request.
    assert http.requests == []


async def test_expired_token_is_not_reused():
    http = FakeHttpClient(token_posts=[_token_ok()])
    auth = make_auth(
        http, access_token="expired", refresh_token="r", expires_at=time.time() - 1
    )

    await auth.async_ensure_token()
    assert http.request_methods() == ["POST token"]


async def test_refresh_token_avoids_the_browser_flow():
    """An expired access token with a live refresh token costs one POST, not a
    three-request login."""
    http = FakeHttpClient(token_posts=[_token_ok()])
    auth = make_auth(http, refresh_token="old-refresh")

    await auth.async_ensure_token()
    assert http.request_methods() == ["POST token"]
    grant = http.requests[0][2]
    assert grant["grant_type"] == "refresh_token"
    assert grant["refresh_token"] == "old-refresh"
    assert auth._access_token == "new-access-token"


async def test_rejected_refresh_token_falls_back_to_full_login():
    """A revoked refresh token must not surface as an auth failure — the full
    login can still succeed."""
    http = FakeHttpClient(
        authorize=_authorize_with_form(),
        form_post=_successful_form_post(),
        token_posts=[FakeResponse(status_code=400, json_data={}), _token_ok()],
    )
    auth = make_auth(http, refresh_token="revoked")

    await auth.async_ensure_token()
    assert http.request_methods() == [
        "POST token",  # refresh attempt, rejected
        "GET other",   # authorize
        "POST other",  # credentials
        "POST token",  # code exchange
    ]


@pytest.mark.parametrize("status", [403, 429, 500, 503])
async def test_a_refresh_refused_by_brunata_does_not_fall_back_to_a_login(status):
    """Bot protection, a rate limit or an outage at Brunata."""
    http = FakeHttpClient(token_posts=[FakeResponse(status_code=status, json_data={})])
    auth = make_auth(http, refresh_token="still-good")

    with pytest.raises(BrunataApiError) as caught:
        await auth.async_ensure_token()

    assert caught.value.status == status
    assert http.request_methods() == ["POST token"]
    assert auth._refresh_token == "still-good"


async def test_a_rate_limited_refresh_carries_retry_after():
    http = FakeHttpClient(
        token_posts=[FakeResponse(status_code=429, headers={"Retry-After": "300"})]
    )
    auth = make_auth(http, refresh_token="still-good")

    with pytest.raises(BrunataApiError) as caught:
        await auth.async_ensure_token()

    assert caught.value.retry_after == 300.0


async def test_live_sso_session_is_not_an_auth_failure():
    """Regression test."""
    http = FakeHttpClient(
        authorize=_authorize_with_sso_redirect("sso-123"), token_posts=[_token_ok()]
    )
    auth = make_auth(http)

    await auth.async_ensure_token()
    # No credential POST: the form was never needed.
    assert http.request_methods() == ["GET other", "POST token"]
    assert http.requests[-1][2]["code"] == "sso-123"


async def test_normal_login_posts_credentials_and_exchanges_the_code():
    http = FakeHttpClient(
        authorize=_authorize_with_form(),
        form_post=_successful_form_post("form-abc"),
        token_posts=[_token_ok()],
    )
    auth = make_auth(http)

    await auth.async_ensure_token()

    credentials = http.requests[1][2]
    assert credentials["username"] == "user@example.com"
    assert credentials["password"] == "s3cret"

    exchange = http.requests[2][2]
    assert exchange["grant_type"] == "authorization_code"
    assert exchange["code"] == "form-abc"
    # PKCE verifier must be sent, and within RFC 7636's length range.
    assert 43 <= len(exchange["code_verifier"]) <= 128


@pytest.mark.parametrize(
    "action",
    [
        # Another host entirely.
        "https://evil.example/iam/login-actions/authenticate?session_code=abc",
        # Brunata's host, but plaintext.
        "http://online.brunata.com/iam/login-actions/authenticate?session_code=abc",
        # Brunata's host over https, but a port nothing there listens on.
        "https://online.brunata.com:8443/iam/login-actions/authenticate?session_code=abc",
        # Relative: no host.
        "/iam/login-actions/authenticate?session_code=abc",
    ],
)
async def test_a_login_form_pointing_elsewhere_never_sees_the_password(action):
    """The action attribute decides where the password goes."""
    html = (
        '<html><body><form id="kc-form-login" '
        f'action="{action}" method="post"></form></body></html>'
    )
    http = FakeHttpClient(authorize=FakeResponse(url=AUTHORIZE_URL, text=html))
    auth = make_auth(http)

    with pytest.raises(BrunataApiError, match="login form posts to"):
        await auth.async_ensure_token()

    # The authorize GET and nothing else: no credential POST was made at all.
    assert http.request_methods() == ["GET other"]


async def test_force_clears_sso_cookies_and_skips_refresh():
    """force means the server rejected a token we believed was valid, so
    neither the SSO cookies nor the refresh token from that same session can be
    trusted to produce a working one."""
    http = FakeHttpClient(
        authorize=_authorize_with_form(),
        form_post=_successful_form_post(),
        token_posts=[_token_ok()],
    )
    auth = make_auth(
        http,
        access_token="rejected",
        refresh_token="same-session",
        expires_at=time.time() + 300,
    )

    await auth.async_ensure_token(force=True)
    assert http.cookies.cleared is True
    # No refresh attempt: the first request is the authorize GET.
    assert http.request_methods()[0] == "GET other"


@pytest.mark.parametrize("status", [200, 400, 401])
async def test_wrong_credentials_raise_auth_error(status):
    """Keycloak re-renders the form instead of redirecting."""
    http = FakeHttpClient(
        authorize=_authorize_with_form(),
        form_post=FakeResponse(status_code=status, text=LOGIN_FORM_HTML),
    )
    auth = make_auth(http)

    # The message matters: a later guard would also reject this, but with an
    # error about the redirect target rather than the credentials.
    with pytest.raises(BrunataAuthError, match="check the email and password"):
        await auth.async_ensure_token()


@pytest.mark.parametrize("status", [403, 404, 429, 500, 503])
async def test_a_failing_credential_post_is_not_a_credentials_error(status):
    """Bot protection, a moved address, a rate limit or an outage at Brunata."""
    http = FakeHttpClient(
        authorize=_authorize_with_form(),
        form_post=FakeResponse(status_code=status, text="<html>blocked</html>"),
    )
    auth = make_auth(http)

    with pytest.raises(BrunataApiError) as caught:
        await auth.async_ensure_token()

    assert caught.value.status == status
    # Stopped at the credential POST: no code exchange was attempted.
    assert http.request_methods() == ["GET other", "POST other"]


async def test_a_rate_limited_credential_post_carries_retry_after():
    """The coordinator's pause is only as good as the number it is given."""
    http = FakeHttpClient(
        authorize=_authorize_with_form(),
        form_post=FakeResponse(status_code=429, headers={"Retry-After": "120"}),
    )
    auth = make_auth(http)

    with pytest.raises(BrunataApiError) as caught:
        await auth.async_ensure_token()

    assert caught.value.status == 429
    assert caught.value.retry_after == 120.0


async def test_a_rate_limited_authorize_request_carries_retry_after():
    """The authorize request already failed as a BrunataApiError with its
    status, but without the Retry-After Brunata sent with it."""
    http = FakeHttpClient(
        authorize=FakeResponse(
            url=AUTHORIZE_URL, status_code=429, headers={"Retry-After": "60"}
        )
    )
    auth = make_auth(http)

    with pytest.raises(BrunataApiError) as caught:
        await auth.async_ensure_token()

    assert caught.value.status == 429
    assert caught.value.retry_after == 60.0


@pytest.mark.parametrize("status", [400, 401, 429, 503])
async def test_a_refused_code_exchange_is_not_a_credentials_error(status):
    """Keycloak has accepted the credentials and issued a code by the time the
    exchange runs, so its failure is never a wrong password. The state is still
    cleared, so nothing half-stored is reused."""
    http = FakeHttpClient(
        authorize=_authorize_with_form(),
        form_post=_successful_form_post(),
        token_posts=[FakeResponse(status_code=status, json_data={})],
    )
    auth = make_auth(http, access_token="stale")

    with pytest.raises(BrunataApiError) as caught:
        await auth.async_ensure_token()

    assert caught.value.status == status
    assert auth._access_token is None
    assert auth._refresh_token is None


async def test_missing_login_form_is_not_a_credentials_error():
    """No form and no code means the flow itself changed shape."""
    http = FakeHttpClient(
        authorize=FakeResponse(url=AUTHORIZE_URL, text="<html></html>")
    )
    auth = make_auth(http)

    with pytest.raises(BrunataApiError):
        await auth.async_ensure_token()


async def test_unexpected_redirect_target_is_not_a_credentials_error():
    """Keycloak issued a redirect, so the credentials were accepted. Where it
    points is a question about the flow, not about the password."""
    http = FakeHttpClient(
        authorize=_authorize_with_form(),
        form_post=FakeResponse(
            status_code=302, headers={"Location": "https://elsewhere.example/?code=x"}
        ),
    )
    auth = make_auth(http)

    with pytest.raises(BrunataApiError):
        await auth.async_ensure_token()


async def test_an_unexpected_redirect_is_reported_without_its_query():
    """The message reaches the log and the diagnostics download."""
    http = FakeHttpClient(
        authorize=_authorize_with_form(),
        form_post=FakeResponse(
            status_code=302,
            headers={
                "Location": "https://online.brunata.com/iam/login-actions/"
                "required-action?session_code=SECRET&execution=UPDATE_PASSWORD"
            },
        ),
    )
    auth = make_auth(http)

    with pytest.raises(BrunataApiError) as caught:
        await auth.async_ensure_token()

    message = str(caught.value)
    assert "/iam/login-actions/required-action" in message
    assert "SECRET" not in message
    assert "session_code" not in message


async def test_redirect_without_code_is_not_a_credentials_error():
    http = FakeHttpClient(
        authorize=_authorize_with_form(),
        form_post=FakeResponse(
            status_code=302,
            headers={"Location": f"{REDIRECT_URI}?error=access_denied"},
        ),
    )
    auth = make_auth(http)

    with pytest.raises(BrunataApiError):
        await auth.async_ensure_token()


async def test_token_endpoint_without_access_token_clears_state():
    """A token response without a token. The credentials were accepted before
    it, so it is a BrunataApiError, and nothing of it is kept."""
    http = FakeHttpClient(
        authorize=_authorize_with_form(),
        form_post=_successful_form_post(),
        token_posts=[_token_ok({"token_type": "Bearer"})],
    )
    # No refresh token, so the browser login runs and its token exchange is
    # the response under test.
    auth = make_auth(http, access_token="stale")

    with pytest.raises(BrunataApiError, match="no access token"):
        await auth.async_ensure_token()
    assert auth._access_token is None
    assert auth._refresh_token is None


@pytest.mark.parametrize("payload", [[], "an error page", 42, None])
async def test_a_token_response_that_is_not_an_object_is_refused(payload):
    """_payload() lets a body through that is not a JSON object."""
    http = FakeHttpClient()
    auth = make_auth(http)

    with pytest.raises(BrunataApiError, match="not an object"):
        auth._store_tokens(payload)


async def test_a_refresh_answered_with_the_wrong_shape_falls_back_to_a_full_login():
    """The half that mattered."""
    http = FakeHttpClient(
        authorize=_authorize_with_form(),
        form_post=_successful_form_post(),
        token_posts=[FakeResponse(json_data=[]), _token_ok()],
    )
    auth = make_auth(http, refresh_token="old-refresh")

    await auth.async_ensure_token()

    assert http.request_methods() == [
        "POST token",  # refresh attempt, answered with a list
        "GET other",   # authorize
        "POST other",  # credentials
        "POST token",  # code exchange
    ]
    assert auth._access_token == "new-access-token"


async def test_a_token_exchange_answered_with_the_wrong_shape_clears_state():
    """The other caller. There is nothing left to fall back to here, so the
    same shape has to end the login with no half-stored token behind it —
    exactly what a response carrying no access token already does.
    """
    http = FakeHttpClient(
        authorize=_authorize_with_form(),
        form_post=_successful_form_post(),
        token_posts=[FakeResponse(json_data=["not", "an", "object"])],
    )
    auth = make_auth(http, access_token="stale")

    with pytest.raises(BrunataApiError, match="not an object"):
        await auth.async_ensure_token()
    assert auth._access_token is None
    assert auth._refresh_token is None


async def test_expiry_is_derived_from_expires_in_only():
    """expires_at is ours to compute. A response carrying no expires_in must
    leave the token immediately unusable rather than inheriting the previous
    one's lifetime — otherwise a dead token is treated as good and the login it
    needed is skipped."""
    http = FakeHttpClient()
    auth = make_auth(http)

    auth._store_tokens({"access_token": "A", "expires_in": TOKEN_LIFETIME_SECONDS})
    assert auth._token_is_usable is True

    auth._store_tokens({"access_token": "B"})
    assert auth._token_is_usable is False


@pytest.mark.parametrize("expires_in", ["one hour", "", [], {}, True, False, float("inf")])
async def test_an_unreadable_expires_in_does_not_escape_the_login(expires_in):
    """_store_tokens() used to call float() on this directly."""
    http = FakeHttpClient()
    auth = make_auth(http)

    auth._store_tokens({"access_token": "A", "expires_in": expires_in})

    assert auth._access_token == "A"
    assert auth._token_is_usable is False


async def test_expiry_has_a_safety_margin():
    """A token expiring in a second must not be sent on a request that takes
    longer than that to complete."""
    http = FakeHttpClient()
    auth = make_auth(http)

    auth._store_tokens({"access_token": "A", "expires_in": 1})
    assert auth._token_is_usable is False


@pytest.mark.parametrize("force", [False, True])
async def test_simultaneous_callers_share_one_login(force):
    """Parallel logins clear each other's cookies and send the password twice."""

    class SlowHttpClient(FakeHttpClient):
        async def request(self, method, url, **kwargs):
            await asyncio.sleep(0)
            return await super().request(method, url, **kwargs)

    http = SlowHttpClient(
        authorize=_authorize_with_form(),
        form_post=_successful_form_post(),
        token_posts=[_token_ok()],
    )
    auth = make_auth(
        http,
        access_token="refused" if force else None,
        expires_at=time.time() + 60 if force else 0.0,
    )

    headers = await asyncio.gather(
        *(auth.async_authorization(force=force) for _ in range(4))
    )

    assert set(headers) == {"Bearer new-access-token"}
    assert http.request_methods() == ["GET other", "POST other", "POST token"]


async def test_a_second_forced_login_is_not_skipped():
    """Only a token obtained while waiting counts, not one from before."""
    http = FakeHttpClient(
        authorize=_authorize_with_form(),
        form_post=_successful_form_post(),
        token_posts=[_token_ok(), _token_ok()],
    )
    auth = make_auth(http)

    await auth.async_ensure_token(force=True)
    await auth.async_ensure_token(force=True)

    assert len(http.requests) == 6
