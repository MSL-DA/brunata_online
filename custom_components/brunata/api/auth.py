"""The Keycloak login and the tokens.

At most four requests, usually none:

    a usable access token          no request
    an expired one, refresh held   one POST to the token endpoint
    neither, or a forced login     authorize, credentials, code exchange

Four when the refresh token is rejected and the full login follows.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import logging
import math
import re
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, urlparse, urlunparse

import httpx

from .const import (
    AUTH_SCOPE,
    AUTHORIZE_URL,
    CLIENT_ID,
    OIDC_BASE_URL,
    REDIRECT_URI,
    TOKEN_URL,
)
from .errors import BrunataApiError, BrunataAuthError
from .http import _payload, _retry_after_seconds, async_request

_LOGGER = logging.getLogger(__name__)

# The action URL of Keycloak's login form.
_LOGIN_FORM_ACTION_RE = re.compile(
    r"""<form[^>]*\bid=["']kc-form-login["'][^>]*\baction=["']([^"']+)["']""",
    re.IGNORECASE,
)

# The only host the credentials may be posted to. See _checked_form_action().
_AUTH_HOST = urlparse(OIDC_BASE_URL).hostname

# Redirect statuses that mean the credentials were accepted. Checked by status,
# not httpx's is_redirect, so a redirect without Location is reported as a
# changed flow rather than a wrong password.
_LOGIN_ACCEPTED_STATUSES = frozenset({301, 302, 303, 307, 308})


# Statuses that say nothing about the password (bot protection, missing
# endpoint, rate limit, server error). They become BrunataApiError, so the
# coordinator retries instead of asking for a new password.
def _is_not_about_the_credentials(status: int) -> bool:
    return status in (403, 404, 429) or status >= 500


# Renew a little before the token expires.
_EXPIRY_MARGIN_SECONDS = 30


def _expires_in_seconds(raw: Any) -> float | None:
    """Read a token lifetime in seconds, or None if it is not a finite number.

    None makes the token count as expired, so the next request logs in again.
    """
    if raw is None:
        return None
    if isinstance(raw, bool):
        _LOGGER.debug("Brunata Online sent an unreadable expires_in: %r", raw)
        return None
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        _LOGGER.debug("Brunata Online sent an unreadable expires_in: %r", raw)
        return None
    if not math.isfinite(seconds):
        _LOGGER.debug("Brunata Online sent a non-finite expires_in: %r", raw)
        return None
    return seconds


def _checked_form_action(raw: str) -> str:
    """Return the login form's action URL, refusing one that is not Brunata's.

    The password is posted to this address, so it is checked before sending:
    https, Brunata's host and the default port. The path is not checked, as it
    changes between Keycloak versions.
    """
    action = html.unescape(raw)
    parsed = urlparse(action)
    try:
        port = parsed.port
    except ValueError:
        # A malformed port; -1 fails the check below.
        port = -1

    if parsed.scheme != "https" or parsed.hostname != _AUTH_HOST or port not in (None, 443):
        # Never the whole URL: it carries Keycloak's one-time session_code,
        # and this message reaches the log and the diagnostics download.
        where = f"{parsed.scheme or '?'}://{parsed.hostname or '?'}"
        if port not in (None, 443):
            where = f"{where}:{port}"
        raise BrunataApiError(
            f"Brunata Online login form posts to {where} — the login flow has changed"
        )
    return action


def _code_from_url(url: Any) -> str | None:
    """Pull the OAuth authorization code out of a redirect URL."""
    return parse_qs(urlparse(str(url)).query).get("code", [None])[0]


def _login_step_failed(response: httpx.Response, step: str) -> BrunataApiError:
    """Describe a login request that failed for a reason other than the password.

    Carries the status, and for 429 the Retry-After seconds.
    """
    status = response.status_code
    return BrunataApiError(
        f"Brunata Online {step} returned {status}",
        status,
        _retry_after_seconds(response) if status == 429 else None,
    )


def _without_query(url: str) -> str:
    """Return a URL without query and fragment, which can hold one-time codes."""
    return urlunparse(urlparse(url)._replace(params="", query="", fragment=""))


class BrunataAuth:
    """Holds one account's credentials and the tokens minted for them."""

    def __init__(self, email: str, password: str, http_client: httpx.AsyncClient) -> None:
        """Borrow the HTTP client owned by BrunataApiClient."""
        self._email = email
        self._password = password
        self._client = http_client

        self._access_token: str | None = None
        self._token_type: str = "Bearer"
        self._refresh_token: str | None = None
        self._expires_at: float = 0.0
        # One login at a time. They share cookies and tokens.
        self._login_lock = asyncio.Lock()

    async def async_authorization(self, *, force: bool = False) -> str:
        """Ensure a usable token and return the Authorization header value."""
        await self.async_ensure_token(force=force)
        return f"{self._token_type} {self._access_token}"

    def diagnostics(self) -> dict[str, Any]:
        """Report whether tokens are held. Never the tokens themselves."""
        return {
            "has_access_token": self._access_token is not None,
            "has_refresh_token": self._refresh_token is not None,
        }

    @property
    def _token_is_usable(self) -> bool:
        return bool(self._access_token) and time.time() < self._expires_at

    def _store_tokens(self, payload: Any) -> None:
        """Record a token response, replacing every field.

        Raises BrunataApiError if the response is not usable.
        """
        if not isinstance(payload, dict):
            raise BrunataApiError(
                "Brunata Online returned a token response that is not an object: "
                f"{type(payload).__name__}"
            )

        access_token = payload.get("access_token")
        if not access_token:
            raise BrunataApiError("Brunata Online returned no access token")

        self._access_token = access_token
        self._token_type = payload.get("token_type") or "Bearer"
        self._refresh_token = payload.get("refresh_token")

        expires_in = _expires_in_seconds(payload.get("expires_in"))
        self._expires_at = (
            time.time() + expires_in - _EXPIRY_MARGIN_SECONDS
            if expires_in is not None
            else 0.0
        )

    def _clear_tokens(self) -> None:
        self._access_token = None
        self._refresh_token = None
        self._expires_at = 0.0

    async def async_ensure_token(self, *, force: bool = False) -> None:
        """Ensure a usable access token, doing as little work as possible."""
        token_before = self._access_token
        async with self._login_lock:
            # A token obtained while waiting for the lock is new enough, also
            # for a forced login.
            if self._token_is_usable and (
                not force or self._access_token != token_before
            ):
                return

            if force:
                # Clear the cookies too, or Keycloak issues a new token from the
                # session that was just refused.
                self._clear_tokens()
                self._client.cookies.clear()
            elif await self._async_try_refresh():
                return

            await self._async_browser_login()

    async def _async_try_refresh(self) -> bool:
        """Redeem the refresh token. Returns False to fall back to a full login.

        Raises BrunataApiError for a status a full login would meet as well.
        """
        if not self._refresh_token:
            return False

        response = await async_request(
            self._client,
            "POST",
            TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "client_id": CLIENT_ID,
                "refresh_token": self._refresh_token,
            },
            follow_redirects=False,
        )
        # A rate limit or outage would meet the full login too, so stop here
        # and keep the refresh token. Anything else (in practice 400 for an
        # expired refresh token) falls back to a full login.
        if _is_not_about_the_credentials(response.status_code):
            raise _login_step_failed(response, "token endpoint")
        if response.status_code != 200:
            _LOGGER.debug(
                "Brunata Online refresh token rejected (%s) — falling back to a full login",
                response.status_code,
            )
            return False

        try:
            self._store_tokens(_payload(response))
        except BrunataApiError:
            return False

        _LOGGER.debug("Brunata Online access token renewed via refresh token")
        return True

    async def _async_browser_login(self) -> None:
        """Run the OAuth 2.0 Authorization Code + PKCE flow."""
        code_verifier = secrets.token_urlsafe(64)
        code_challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode()).digest())
            .decode()
            .rstrip("=")
        )

        auth_code = await self._async_authorize(code_challenge)
        response = await async_request(
            self._client,
            "POST",
            TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "client_id": CLIENT_ID,
                "redirect_uri": REDIRECT_URI,
                "code": auth_code,
                "code_verifier": code_verifier,
            },
            follow_redirects=False,
        )
        # The credentials were accepted at this point, so a failure here is
        # BrunataApiError, not BrunataAuthError.
        if response.status_code != 200:
            self._clear_tokens()
            raise _login_step_failed(response, "token endpoint")

        try:
            self._store_tokens(_payload(response))
        except BrunataApiError:
            self._clear_tokens()
            raise

    async def _async_authorize(self, code_challenge: str) -> str:
        """Obtain an authorization code, logging in if we have to."""
        page = await async_request(
            self._client,
            "GET",
            AUTHORIZE_URL,
            params={
                "client_id": CLIENT_ID,
                "redirect_uri": REDIRECT_URI,
                "scope": AUTH_SCOPE,
                "response_type": "code",
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
            },
            follow_redirects=True,
        )
        if page.status_code >= 400:
            raise _login_step_failed(page, "authorize endpoint")

        # A live SSO session redirects straight back with a code and no form.
        if auth_code := _code_from_url(page.url):
            _LOGGER.debug("Brunata Online SSO session still active — no login form needed")
            return auth_code

        # A missing form means the flow changed, not that the password is wrong.
        match = _LOGIN_FORM_ACTION_RE.search(page.text)
        if not match:
            raise BrunataApiError(
                "Brunata Online login form not found — the login flow has changed"
            )

        auth = await async_request(
            self._client,
            "POST",
            _checked_form_action(match.group(1)),
            data={
                "username": self._email,
                "password": self._password,
                "credentialId": "",
            },
            follow_redirects=False,
        )
        # Keycloak redirects on success and re-renders the form on a wrong
        # password.
        if _is_not_about_the_credentials(auth.status_code):
            raise _login_step_failed(auth, "login form")
        if auth.status_code not in _LOGIN_ACCEPTED_STATUSES:
            raise BrunataAuthError(
                "Brunata Online rejected the login — check the email and password"
            )

        # The credentials were accepted; an unexpected redirect is a changed flow.
        location = auth.headers.get("Location", "")
        if not location.startswith(REDIRECT_URI):
            raise BrunataApiError(
                f"Unexpected redirect after login: {_without_query(location) or '(none)'}"
            )

        auth_code = _code_from_url(location)
        if not auth_code:
            raise BrunataApiError("Brunata Online returned no authorization code")

        _LOGGER.debug("Brunata Online login form accepted the credentials")
        return auth_code
