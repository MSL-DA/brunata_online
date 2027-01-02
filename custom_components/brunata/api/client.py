"""The client that fetches Brunata's data for one account."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from functools import partial
from typing import Any

import httpx

from homeassistant.core import HomeAssistant

from .auth import BrunataAuth
from .const import API_URL, DEFAULT_HEADERS, LOCALE, REFERER_URL, REQUEST_TIMEOUT
from .errors import BrunataApiError, BrunataAuthError, BrunataConnectionError, BrunataError
from .http import _payload, _token_was_refused, async_request
from .models import BrunataMeter, ParseReport
from .parse import _parse_daily_consumption, _parse_meters

_LOGGER = logging.getLogger(__name__)


class BrunataApiClient:
    """Talks to Brunata Online on behalf of one account."""

    def __init__(self, email: str, password: str, http_client: httpx.AsyncClient) -> None:
        """Use async_create() instead; it builds the HTTP client correctly."""
        self._client = http_client
        # Same HTTP client: Keycloak's SSO cookies live on it.
        self._auth = BrunataAuth(email, password, http_client)

        self._meter_types: list[str] = []
        self._measurement_units: list[str] = []
        self._lookup_tables_loaded = False
        # A unit did not resolve, so the next poll fetches the tables again.
        self._lookup_tables_outdated = False
        self._last_parse_report = ParseReport(frozenset(), 0)
        # Brunata's answers about consumption since the last poll, by
        # allocation unit and period. A failure is an answer too.
        self._consumption_lock = asyncio.Lock()
        self._consumption_answers: dict[tuple[str, datetime, datetime], Any] = {}

    @classmethod
    async def async_create(
        cls, hass: HomeAssistant, email: str, password: str
    ) -> BrunataApiClient:
        """Build a client with its own HTTP client.

        Not Home Assistant's shared client: that one is closed by Home
        Assistant, and this one holds session cookies that must go when the
        entry unloads. Built in the executor because it reads certificates
        from disk.
        """
        http_client = await hass.async_add_executor_job(
            partial(
                httpx.AsyncClient,
                timeout=httpx.Timeout(REQUEST_TIMEOUT),
                headers=DEFAULT_HEADERS,
            )
        )
        return cls(email, password, http_client)

    def diagnostics(self) -> dict[str, Any]:
        """Return the client's state for the diagnostics download. No tokens."""
        return {
            "lookup_tables_loaded": self._lookup_tables_loaded,
            "meter_types": list(self._meter_types),
            "measurement_units": list(self._measurement_units),
            **self._auth.diagnostics(),
        }

    def last_parse_report(self) -> ParseReport:
        """Return what the most recent async_get_meters() call saw."""
        return self._last_parse_report

    async def async_close(self) -> None:
        """Close the HTTP client. Called on unload, or every reload leaks one."""
        await self._client.aclose()

    async def async_get_meters(self) -> dict[str, BrunataMeter]:
        """Return every mounted meter, keyed by meter ID."""
        self._consumption_answers.clear()
        await self._async_ensure_lookup_tables()

        response = await self._async_authenticated_get(
            f"{API_URL}/consumer/metersforconsumer"
        )

        parsed = _parse_meters(
            _payload(response),
            meter_types=self._meter_types,
            measurement_units=self._measurement_units,
        )
        self._last_parse_report = parsed.report
        self._lookup_tables_outdated = bool(parsed.report.unresolved_unit_meter_ids)
        return parsed.meters

    async def async_get_daily_consumption(
        self,
        meter_id: str,
        allocation_unit: str,
        start: datetime,
        end: datetime,
    ) -> list[float | None] | None:
        """Return Brunata's daily consumption for one meter between two times.

        Used by sensor.py to check whether a fall in a heat cost allocator is
        the annual reset: Brunata's own figures run across that reset without
        going negative. An entry is None where Brunata sent null; the result is
        None if the meter is not in the answer.

        The endpoint takes no meter id. It returns every meter in the
        allocation unit, and the meter is picked out by meterId. Meters asking
        about the same period after the same poll therefore share one request.
        """
        key = (allocation_unit, start, end)
        async with self._consumption_lock:
            if key not in self._consumption_answers:
                try:
                    self._consumption_answers[key] = await self._async_fetch_consumption(*key)
                except BrunataError as err:
                    self._consumption_answers[key] = err
            answer = self._consumption_answers[key]
        if isinstance(answer, BrunataError):
            raise answer
        return _parse_daily_consumption(answer, meter_id, start, end)

    async def _async_fetch_consumption(
        self, allocation_unit: str, start: datetime, end: datetime
    ) -> Any:
        """Fetch the daily consumption of every meter in an allocation unit."""
        response = await self._async_authenticated_get(
            f"{API_URL}/consumer/consumption",
            params={
                "startdate": start.isoformat(timespec="milliseconds"),
                "enddate": end.isoformat(timespec="milliseconds"),
                "interval": "D",
                "allocationunit": allocation_unit,
            },
        )
        return _payload(response)

    async def _async_ensure_lookup_tables(self) -> None:
        """Fetch the lookup tables if needed, or fail the update.

        Without them a unit would be a bare number, and Home Assistant treats
        a changed unit as a new series and drops the old statistics. Failing
        one poll is the cheaper outcome.

        Tables already held are fetched again only after a unit did not
        resolve, and are kept if that fails: they still serve the other meters.
        """
        if not self._lookup_tables_loaded:
            await self._async_load_lookup_tables()
        elif self._lookup_tables_outdated:
            try:
                await self._async_load_lookup_tables()
            except (BrunataApiError, BrunataConnectionError) as err:
                if isinstance(err, BrunataApiError) and err.status == 429:
                    raise
                _LOGGER.debug("Keeping the lookup tables already loaded: %s", err)

    async def _async_load_lookup_tables(self) -> None:
        """Fetch the lookup tables, replacing those held only if they are usable."""
        response = await self._async_authenticated_get(
            f"{API_URL}/locales/{LOCALE}/common"
        )
        payload = _payload(response)
        mappers = payload.get("mappers") if isinstance(payload, dict) else None
        if not isinstance(mappers, dict):
            raise BrunataApiError("Brunata Online locale resource carried no mappers")

        meter_types = list(mappers.get("meterType") or [])
        measurement_units = list(mappers.get("measurementUnit") or [])

        if not meter_types or not measurement_units:
            raise BrunataApiError(
                f"Brunata Online locale resource carried {len(meter_types)} meter "
                f"types and {len(measurement_units)} units, so meter types "
                "and units cannot be resolved"
            )

        self._meter_types = meter_types
        self._measurement_units = measurement_units
        self._lookup_tables_loaded = True

        # Logged in full: the tables are the same for every account and hold
        # no personal data.
        _LOGGER.debug(
            "Loaded Brunata Online lookup tables (%s meter types, %s units). "
            "meterType=%s measurementUnit=%s",
            len(self._meter_types),
            len(self._measurement_units),
            self._meter_types,
            self._measurement_units,
        )

    async def _async_authenticated_get(
        self, url: str, params: dict[str, str] | None = None
    ) -> httpx.Response:
        """GET an API endpoint, retrying once with a fresh login.

        A cached token can be rejected even though it looks valid, with 401,
        403 or an error body and HTTP 200. After the fresh login a 401 or the
        error body, which _payload() raises, means the credentials are wrong.
        A 403 does not: the login just succeeded, and bot protection also
        answers 403.
        """
        response = await self._async_get(url, force_login=False, params=params)
        if not _token_was_refused(response):
            return response

        _LOGGER.warning(
            "Brunata Online refused a cached token (HTTP %s) — retrying once with a "
            "fresh login",
            response.status_code,
        )
        response = await self._async_get(url, force_login=True, params=params)

        if response.status_code == 401:
            raise BrunataAuthError(
                "Brunata Online returned 401 even after a fresh login. Check "
                "credentials and account access."
            )
        if response.status_code == 403:
            raise BrunataApiError(
                "Brunata Online returned 403 even after a fresh login. The login "
                "succeeded, so this is the server refusing the request, not a "
                "wrong password.",
                403,
            )
        return response

    async def _async_get(
        self,
        url: str,
        *,
        force_login: bool,
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Log in if needed, then GET the URL with the API's expected headers."""
        authorization = await self._auth.async_authorization(force=force_login)
        return await async_request(
            self._client,
            "GET",
            url,
            params=params,
            headers={"Authorization": authorization, "Referer": REFERER_URL},
        )

