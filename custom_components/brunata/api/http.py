"""Sending a request to Brunata and reading what comes back."""

from __future__ import annotations

import logging
import math
from typing import Any

import httpx

from .errors import BrunataApiError, BrunataAuthError, BrunataConnectionError

_LOGGER = logging.getLogger(__name__)


def _retry_after_seconds(response: httpx.Response) -> float | None:
    """Read Retry-After in its delay-seconds form, or None.

    The HTTP-date form is ignored; the coordinator then uses its default pause.
    Non-finite values ("inf", "1e400") are refused, since they would overflow
    timedelta in the coordinator. Very large finite values are capped there.
    """
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        seconds = float(str(raw).strip())
    except ValueError:
        _LOGGER.debug("Brunata Online sent an unreadable Retry-After: %r", raw)
        return None
    if not math.isfinite(seconds):
        _LOGGER.debug("Brunata Online sent a non-finite Retry-After: %r", raw)
        return None
    return seconds if seconds > 0 else None


def _is_not_authorized(payload: Any) -> bool:
    """Return True for the error body Brunata sends for a refused token."""
    if not isinstance(payload, dict):
        return False
    message = payload.get("errorMessage")
    return payload.get("errorCode") == "WB_WEBSERVICES_0011" or (
        isinstance(message, str) and "Not authorized" in message
    )


def _token_was_refused(response: httpx.Response) -> bool:
    """Return True if a fresh login may help: 401, 403 or the error body."""
    status = response.status_code
    if status in (401, 403):
        return True
    if status in (404, 429) or status >= 500:
        return False
    try:
        return _is_not_authorized(response.json())
    except ValueError:
        return False


def _payload(response: httpx.Response) -> Any:
    """Decode a JSON response, raising on anything that isn't usable."""
    status = response.status_code

    if status == 429:
        raise BrunataApiError(
            f"Brunata Online rate limit reached ({status})",
            status,
            _retry_after_seconds(response),
        )
    if status >= 500:
        raise BrunataApiError(f"Brunata Online server error ({status})", status)
    if status == 404:
        raise BrunataApiError(f"Brunata Online endpoint not found ({status})", status)

    try:
        payload = response.json()
    except ValueError as err:
        raise BrunataApiError(f"Brunata Online returned invalid JSON: {err}", status) from err

    # Brunata reports some errors with HTTP 200 and an error body.
    if isinstance(payload, dict) and (
        payload.get("errorCode") is not None or payload.get("errorMessage") is not None
    ):
        code = payload.get("errorCode")
        message = payload.get("errorMessage")
        if _is_not_authorized(payload):
            raise BrunataAuthError(f"Brunata Online authentication failed: {message}")
        raise BrunataApiError(f"Brunata Online returned error {code}: {message}", status)

    return payload


async def async_request(
    client: httpx.AsyncClient, method: str, url: str, **kwargs: Any
) -> httpx.Response:
    """Perform a request, turning transport failures into BrunataConnectionError.

    httpx.RequestError covers timeouts, network errors, too many redirects and
    broken encodings. httpx.InvalidURL is outside it on purpose: a URL this
    integration built wrong should fail loudly, not look like a network problem.
    """
    try:
        return await client.request(method, url, **kwargs)
    except httpx.RequestError as err:
        raise BrunataConnectionError(f"Cannot reach Brunata Online: {err}") from err
