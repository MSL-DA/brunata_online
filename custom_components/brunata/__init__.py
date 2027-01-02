"""The Brunata integration."""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.typing import ConfigType
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    BrunataApiClient,
    BrunataApiError,
    BrunataAuthError,
    BrunataConnectionError,
    BrunataError,
    BrunataMeter,
    ParseReport,
    redact_email,
)
from .const import (
    ALLOCATOR_TOTAL_DEVICE_SUFFIX,
    DEVICE_ID_PREFIX,
    DOMAIN,
    ENTRY_TITLE,
    HEAT_COST_ALLOCATOR_TYPE,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type BrunataConfigEntry = ConfigEntry[BrunataDataUpdateCoordinator]

# Each install polls once an hour at a fixed second between xx:59:15 and
# xx:59:44, derived from its entry id. The 16 seconds left before the hour are
# there so a reading normally lands in the hour it was polled. Not guaranteed:
# REQUEST_TIMEOUT applies to each phase of each request, not to the whole poll.
_POLL_WINDOW_BASE_MINUTE = 59
_POLL_WINDOW_BASE_SECOND = 15
_POLL_WINDOW_SPREAD_SECONDS = 30

# Pause after a 429 without a usable Retry-After. Under an hour, so the next
# scheduled poll is not skipped.
_RATE_LIMIT_DEFAULT_BACKOFF = timedelta(minutes=55)

# Upper limit on the pause Brunata can ask for.
_RATE_LIMIT_MAX_BACKOFF = timedelta(hours=24)

# Failures in a row before a warning, and how often it is repeated.
_FAILURES_BEFORE_WARNING = 3
_FAILURE_WARNING_INTERVAL = timedelta(hours=24)

# An empty meter list right after one with meters is ignored until the next
# hourly poll confirms it. Under an hour, so that poll is not ignored as well,
# and long enough that two manual refreshes do not count as two polls.
_EMPTY_LIST_CONFIRMED_AFTER = timedelta(minutes=30)

# Wait after a rejected login before the same password is sent again. The first
# retry is the next hourly poll, in case the rejection was a mistake; after
# that once a day. Both are a little short, so the scheduled poll is not missed.
# A new password reloads the entry, which builds a new coordinator.
_LOGIN_FIRST_RETRY = timedelta(minutes=55)
_LOGIN_LATER_RETRY = timedelta(hours=23, minutes=55)

# The 429 deadline per config entry. In hass.data, because every setup retry
# builds a new coordinator.
_RATE_LIMITS_KEY = f"{DOMAIN}_rate_limited_until"


def _rate_limits(hass: HomeAssistant) -> dict[str, datetime]:
    return hass.data.setdefault(_RATE_LIMITS_KEY, {})


def _entry_jitter_seconds(entry_id: str) -> int:
    """Return a stable offset within the poll window, derived from the entry id."""
    digest = hashlib.sha256(entry_id.encode()).hexdigest()
    return int(digest, 16) % _POLL_WINDOW_SPREAD_SECONDS


def _jittered_poll_time(entry_id: str) -> tuple[int, int]:
    """Return the (minute, second) this entry polls at."""
    second = _POLL_WINDOW_BASE_SECOND + _entry_jitter_seconds(entry_id)
    return _POLL_WINDOW_BASE_MINUTE, second


@callback
def _remove_email_from_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Take the email out of the title and unique_id Home Assistant can log.

    Both held it until 1.6.6. Any other title the user chose is kept.
    """
    email = entry.data[CONF_EMAIL].strip().casefold()
    title = entry.title
    if "@" in title or email in title.casefold():
        title = ENTRY_TITLE
    if title != entry.title or entry.unique_id is not None:
        hass.config_entries.async_update_entry(entry, title=title, unique_id=None)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Clean the entries before Home Assistant sets up, and may log, any of them."""
    for entry in hass.config_entries.async_entries(DOMAIN, include_ignore=False):
        _remove_email_from_entry(hass, entry)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: BrunataConfigEntry) -> bool:
    """Set up Brunata from a config entry."""
    until = _rate_limits(hass).get(entry.entry_id)
    if until is not None and dt_util.utcnow() < until:
        raise ConfigEntryNotReady(f"Brunata Online rate-limited this integration until {until}")

    client = await BrunataApiClient.async_create(
        hass, entry.data[CONF_EMAIL], entry.data[CONF_PASSWORD]
    )
    coordinator = BrunataDataUpdateCoordinator(hass, entry, client)

    try:
        await coordinator.async_config_entry_first_refresh()
    except BaseException:
        # Unload will not run for an abandoned setup, so close the client here.
        # BaseException also covers cancellation at shutdown.
        await client.async_close()
        raise

    entry.runtime_data = coordinator

    async def _handle_scheduled_refresh(now: datetime) -> None:
        """Refresh on the wall clock rather than on a rolling interval."""
        if not coordinator.async_should_poll(now):
            return
        await coordinator.async_refresh()

    # On the wall clock rather than update_interval, which would drift with
    # each restart.
    jitter_minute, jitter_second = _jittered_poll_time(entry.entry_id)
    entry.async_on_unload(
        async_track_time_change(
            hass,
            _handle_scheduled_refresh,
            minute=jitter_minute,
            second=jitter_second,
        )
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: BrunataConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator: BrunataDataUpdateCoordinator | None = getattr(
            entry, "runtime_data", None
        )
        if coordinator is not None:
            await coordinator.client.async_close()

    return unload_ok


def _device_log_name(device: dr.DeviceEntry) -> str:
    """Return a device's name and id for the log.

    An older version may have stored a name with an email address in it.
    """
    return redact_email(f"{device.name} ({device.id})")


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    entry: BrunataConfigEntry,
    device: dr.DeviceEntry,
) -> bool:
    """Decide whether a meter's device may be deleted.

    Allowed only when the meter is provably gone: the last update did not fail,
    the last meter list from Brunata was not empty, and this meter is neither
    in it nor skipped for an unresolved unit. During an outage that list is the
    one from before the outage. A wrong yes deletes the entity and its
    statistics; a wrong no can be fixed by deleting the config entry.

    Agreeing also forgets the meter id, so the entity can be built again if
    Brunata reports the meter later.
    """
    coordinator: BrunataDataUpdateCoordinator | None = getattr(
        entry, "runtime_data", None
    )
    if coordinator is None:
        _LOGGER.debug(
            "Refusing to remove device %s: the config entry is not loaded, so "
            "there is no meter list to check it against",
            _device_log_name(device),
        )
        return False

    if not coordinator.last_update_success:
        _LOGGER.debug(
            "Refusing to remove device %s: the last update failed, so the "
            "meter list cannot be trusted to be complete",
            _device_log_name(device),
        )
        return False

    if not coordinator.last_parse.raw_item_count:
        _LOGGER.debug(
            "Refusing to remove device %s: the last poll returned no meters at "
            "all, which says nothing about this one",
            _device_log_name(device),
        )
        return False

    # The total sensor's device, while any heat cost allocator remains.
    if (DOMAIN, f"{entry.entry_id}{ALLOCATOR_TOTAL_DEVICE_SUFFIX}") in device.identifiers:
        return not coordinator.last_parse.unresolved_unit_meter_ids and not any(
            meter.meter_type_code == HEAT_COST_ALLOCATOR_TYPE
            for meter in (coordinator.data or {}).values()
        )

    present = set(coordinator.data or {}) | (
        coordinator.last_parse.unresolved_unit_meter_ids
    )
    live = {(DOMAIN, f"{DEVICE_ID_PREFIX}{meter_id}") for meter_id in present}
    if device.identifiers & live:
        return False

    for domain, identifier in device.identifiers:
        if domain == DOMAIN and identifier.startswith(DEVICE_ID_PREFIX):
            coordinator.known_meter_ids.discard(
                identifier.removeprefix(DEVICE_ID_PREFIX)
            )
    return True


class BrunataDataUpdateCoordinator(DataUpdateCoordinator[dict[str, BrunataMeter]]):
    """Fetch meter data from Brunata on a schedule."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: BrunataConfigEntry,
        client: BrunataApiClient,
    ) -> None:
        """Initialize."""
        self.client = client
        # Meter ids the sensor platform has built entities for in this run.
        self.known_meter_ids: set[str] = set()
        self.last_parse = ParseReport(frozenset(), 0)
        self.consecutive_failures = 0
        self.last_success: datetime | None = None
        # An outage (no connection, or a 5xx) keeps last_update_success True, so
        # diagnostics needs these to show it.
        self.last_connection_error: str | None = None
        self._last_failure_warning: datetime | None = None
        # When Brunata first answered without any meters, after having had some.
        self._empty_list_since: datetime | None = None
        # After a rejected login: when it may be tried again, and why it failed.
        self.login_retry_at: datetime | None = None
        self._login_error = ""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            # No update_interval: async_setup_entry schedules the polls.
        )

    @property
    def rate_limited_until(self) -> datetime | None:
        """When polling may resume after a 429, or None."""
        return _rate_limits(self.hass).get(self.config_entry.entry_id)

    @rate_limited_until.setter
    def rate_limited_until(self, value: datetime | None) -> None:
        if value is None:
            _rate_limits(self.hass).pop(self.config_entry.entry_id, None)
        else:
            _rate_limits(self.hass)[self.config_entry.entry_id] = value

    @property
    def is_rate_limited(self) -> bool:
        """Return True while a 429 pause is running."""
        until = self.rate_limited_until
        return until is not None and dt_util.utcnow() < until

    @property
    def is_login_paused(self) -> bool:
        """Return True while a rejected password must not be sent again."""
        return self.login_retry_at is not None and dt_util.utcnow() < self.login_retry_at

    def _start_login_pause(self, error: str) -> None:
        """Hold back the rejected password. Cleared by a successful update."""
        wait = _LOGIN_FIRST_RETRY if self.login_retry_at is None else _LOGIN_LATER_RETRY
        self.login_retry_at = dt_util.utcnow() + wait
        self._login_error = error
        _LOGGER.info(
            "Brunata Online rejected the login; not trying the same password again until %s",
            self.login_retry_at,
        )

    @callback
    def async_start_rate_limit_pause(self, retry_after: float | None) -> None:
        """Pause all requests after a 429. A longer running pause is kept."""
        # Capped in seconds before building the timedelta, which would
        # otherwise overflow on a huge Retry-After.
        wait = (
            timedelta(seconds=min(retry_after, _RATE_LIMIT_MAX_BACKOFF.total_seconds()))
            if retry_after is not None
            else _RATE_LIMIT_DEFAULT_BACKOFF
        )
        until = dt_util.utcnow() + wait
        if self.rate_limited_until is not None and until <= self.rate_limited_until:
            return
        self.rate_limited_until = until
        _LOGGER.warning(
            "Brunata Online rate-limited this integration; not polling again until %s", until
        )

    def _log_outage(self, error: str) -> None:
        """INFO for a single failure, WARNING once failures keep coming."""
        self.consecutive_failures += 1
        now = dt_util.utcnow()
        if self.consecutive_failures < _FAILURES_BEFORE_WARNING or (
            self._last_failure_warning is not None
            and now - self._last_failure_warning < _FAILURE_WARNING_INTERVAL
        ):
            _LOGGER.info("%s — keeping last known values", error)
            return
        self._last_failure_warning = now
        _LOGGER.warning(
            "Brunata Online is unavailable: %d polls in a row have failed, last successful "
            "update %s, last error: %s. The sensors keep their last known values until "
            "Brunata Online answers again",
            self.consecutive_failures,
            self.last_success,
            error,
        )

    def _keep_values_in_outage(self, err: BrunataError) -> dict[str, BrunataMeter]:
        """Return the previous values, so the statistics get no gap.

        Raises UpdateFailed if there are none, or if the previous update failed
        for another reason: returning normally would make Home Assistant log
        that the connection has recovered.
        """
        self.last_connection_error = str(err)
        if self.data is None:
            raise UpdateFailed(str(err)) from err
        self._log_outage(str(err))
        if not self.last_update_success:
            raise UpdateFailed(str(err)) from err
        return self.data

    def _is_unconfirmed_empty_list(self, report: ParseReport) -> bool:
        """Return True if an empty meter list should be ignored for now.

        Brunata listing no meters at all is more likely a fault than every
        meter being gone, but a second poll with the same answer is believed.
        """
        had_meters = bool(self.data or self.last_parse.unresolved_unit_meter_ids)
        if report.raw_item_count or not had_meters:
            self._empty_list_since = None
            return False

        now = dt_util.utcnow()
        if self._empty_list_since is None:
            self._empty_list_since = now
            _LOGGER.info(
                "Brunata Online listed no meters — keeping last known values until the next poll"
            )
        if now - self._empty_list_since < _EMPTY_LIST_CONFIRMED_AFTER:
            return True

        self._empty_list_since = None
        _LOGGER.warning(
            "Brunata Online still lists no meters. The sensors are unavailable until it "
            "lists them again"
        )
        return False

    @callback
    def async_should_poll(self, now: datetime) -> bool:
        """Return False only during a 429 pause or after a rejected login.

        Every other hour polls. A slower schedule would book readings in the
        wrong hour, since Home Assistant counts consumption in the hour it was
        polled.
        """
        if self.rate_limited_until is not None:
            if now < self.rate_limited_until:
                _LOGGER.debug(
                    "Skipping this poll: Brunata Online rate-limited us until %s",
                    self.rate_limited_until,
                )
                return False
            # Cleared only here. async_setup_entry() reads it but never clears it.
            self.rate_limited_until = None

        if self.login_retry_at is not None and now < self.login_retry_at:
            _LOGGER.debug(
                "Skipping this poll: Brunata Online rejected the login, next try after %s",
                self.login_retry_at,
            )
            return False

        return True

    async def _async_update_data(self) -> dict[str, BrunataMeter]:
        """Fetch data from the API."""
        # The schedule checks async_should_poll(); these stop a manual refresh
        # (homeassistant.update_entity).
        if self.is_rate_limited:
            raise UpdateFailed(
                f"Brunata Online rate-limited this integration until {self.rate_limited_until}"
            )
        if self.is_login_paused:
            raise ConfigEntryAuthFailed(self._login_error)

        try:
            meters = await self.client.async_get_meters()
        except BrunataAuthError as err:
            self._start_login_pause(str(err))
            raise ConfigEntryAuthFailed(str(err)) from err
        except BrunataConnectionError as err:
            return self._keep_values_in_outage(err)
        except BrunataApiError as err:
            if err.status is not None and err.status >= 500:
                return self._keep_values_in_outage(err)
            if err.status == 429:
                self.async_start_rate_limit_pause(err.retry_after)
            raise UpdateFailed(str(err)) from err

        # Brunata answered, so the login was accepted.
        self.login_retry_at = None
        report = self.client.last_parse_report()
        if self._is_unconfirmed_empty_list(report):
            return self.data

        # Only on success, so last_parse always describes the same poll as data.
        self.last_parse = report
        if self._last_failure_warning is not None:
            _LOGGER.info(
                "Brunata Online answers again after %d failed polls", self.consecutive_failures
            )
        self.consecutive_failures = 0
        self._last_failure_warning = None
        self.last_success = dt_util.utcnow()
        self.last_connection_error = None
        return meters
