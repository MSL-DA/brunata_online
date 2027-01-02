"""Test Brunata integration setup and teardown."""

import asyncio
import logging
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.brunata import (
    _POLL_WINDOW_SPREAD_SECONDS,
    BrunataDataUpdateCoordinator,
    _jittered_poll_time,
    async_remove_config_entry_device,
    async_setup_entry,
)
from custom_components.brunata.api import (
    BrunataApiError,
    BrunataAuthError,
    BrunataConnectionError,
    ParseReport,
)
from custom_components.brunata.const import DOMAIN


def _entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": "test@example.com", "password": "password123"},
    )
    entry.add_to_hass(hass)
    return entry


async def test_setup_entry(hass: HomeAssistant, mock_brunata_client):
    """Test a successful setup."""
    entry = _entry(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    # The coordinator lives on the entry, not in hass.data[DOMAIN].
    assert isinstance(entry.runtime_data, BrunataDataUpdateCoordinator)


async def test_unload_entry_closes_the_client(hass: HomeAssistant, mock_brunata_client):
    """The API client owns an httpx session; without closing it every reload
    leaks keep-alive sockets for the life of the process."""
    entry = _entry(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.NOT_LOADED
    mock_brunata_client.async_close.assert_awaited()


async def test_failed_setup_still_closes_the_client(
    hass: HomeAssistant, mock_brunata_client
):
    """Setup is abandoned before runtime_data is set, so async_unload_entry
    never runs for this attempt — without closing here, every retry during a
    slow network start leaks a client."""
    entry = _entry(hass)
    mock_brunata_client.async_get_meters = AsyncMock(
        side_effect=BrunataConnectionError("network not up yet")
    )

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    mock_brunata_client.async_close.assert_awaited()


async def test_auth_failure_during_setup_starts_reauth(
    hass: HomeAssistant, mock_brunata_client
):
    """Bad credentials must prompt for re-authentication rather than retry
    forever with a password that will never work."""
    entry = _entry(hass)
    mock_brunata_client.async_get_meters = AsyncMock(
        side_effect=BrunataAuthError("credentials rejected")
    )

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert any(flow["context"].get("source") == "reauth" for flow in flows)


# --- removing a device whose meter is gone --------------------------------


async def _setup_with_meter(
    hass: HomeAssistant, mock_brunata_client, mock_meter, device_for_meter
):
    """Set up the entry with one meter and return the entry and its device."""
    entry = _entry(hass)
    mock_brunata_client.async_get_meters = AsyncMock(
        return_value={"12345": mock_meter}
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    device = device_for_meter(hass, entry, "12345")
    assert device is not None
    return entry, device


async def test_a_device_whose_meter_is_gone_can_be_removed(
    hass: HomeAssistant, mock_brunata_client, mock_meter, device_for_meter
):
    """Home Assistant only offers the delete button when this function exists."""
    entry, device = await _setup_with_meter(
        hass, mock_brunata_client, mock_meter, device_for_meter
    )

    # Brunata dismounts the meter, so _parse_meters() drops it from the payload.
    mock_brunata_client.async_get_meters = AsyncMock(return_value={})
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert await async_remove_config_entry_device(hass, entry, device) is True


async def test_a_device_whose_meter_still_reports_cannot_be_removed(
    hass: HomeAssistant, mock_brunata_client, mock_meter, device_for_meter
):
    """Deleting a live meter's device would recreate it on the next poll and
    lose whatever the user had set on it in the meantime."""
    entry, device = await _setup_with_meter(
        hass, mock_brunata_client, mock_meter, device_for_meter
    )

    assert await async_remove_config_entry_device(hass, entry, device) is False


async def test_removing_a_device_lets_the_meter_come_back(
    hass: HomeAssistant, mock_brunata_client, mock_meter, device_for_meter
):
    """Deleting the device has to let the entity be built again."""
    entry, device = await _setup_with_meter(
        hass, mock_brunata_client, mock_meter, device_for_meter
    )
    coordinator = entry.runtime_data
    assert coordinator.known_meter_ids == {"12345"}

    mock_brunata_client.async_get_meters = AsyncMock(return_value={})
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert await async_remove_config_entry_device(hass, entry, device) is True
    assert coordinator.known_meter_ids == set()


async def test_a_meter_that_is_merely_gone_is_not_forgotten(
    hass: HomeAssistant, mock_brunata_client, mock_meter, device_for_meter
):
    """The other half, and the trap in the obvious fix."""
    entry, _ = await _setup_with_meter(
        hass, mock_brunata_client, mock_meter, device_for_meter
    )
    coordinator = entry.runtime_data

    mock_brunata_client.async_get_meters = AsyncMock(return_value={})
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.known_meter_ids == {"12345"}


async def test_nothing_is_removable_when_brunata_reported_no_meters_at_all(
    hass: HomeAssistant,
    mock_brunata_client,
    mock_meter,
    device_for_meter,
    freezer: FrozenDateTimeFactory,
):
    """A payload with zero entries is a *successful* update, and with empty data
    once a second poll has confirmed it."""
    entry, device = await _setup_with_meter(
        hass, mock_brunata_client, mock_meter, device_for_meter
    )

    mock_brunata_client.async_get_meters = AsyncMock(return_value={})
    mock_brunata_client.last_parse_report.return_value = ParseReport(frozenset(), 0)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert await async_remove_config_entry_device(hass, entry, device) is False

    freezer.tick(timedelta(hours=1))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    # The premise, asserted rather than assumed: this is a *successful* update.
    assert entry.runtime_data.last_update_success is True
    assert entry.runtime_data.data == {}

    assert await async_remove_config_entry_device(hass, entry, device) is False


async def test_a_meter_skipped_for_an_unusable_unit_is_not_removable(
    hass: HomeAssistant, mock_brunata_client, mock_meter, device_for_meter
):
    """It is missing from the payload, but it is not gone."""
    entry, device = await _setup_with_meter(
        hass, mock_brunata_client, mock_meter, device_for_meter
    )

    mock_brunata_client.async_get_meters = AsyncMock(return_value={})
    mock_brunata_client.last_parse_report.return_value = ParseReport(
        frozenset({"12345"}), 1
    )
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert entry.runtime_data.last_update_success is True
    assert await async_remove_config_entry_device(hass, entry, device) is False

    # And its id is not forgotten, so the entity is not rebuilt as a duplicate
    # when the unit resolves again.
    assert entry.runtime_data.known_meter_ids == {"12345"}


async def test_a_failed_update_leaves_the_previous_parse_report_alone(
    hass: HomeAssistant, mock_brunata_client, mock_meter, device_for_meter
):
    """The report and the data are read together and must describe one poll."""
    entry, _ = await _setup_with_meter(
        hass, mock_brunata_client, mock_meter, device_for_meter
    )
    coordinator = entry.runtime_data
    before = coordinator.last_parse

    mock_brunata_client.async_get_meters = AsyncMock(
        side_effect=BrunataApiError("Brunata Online endpoint not found (404)", 404)
    )
    mock_brunata_client.last_parse_report.return_value = ParseReport(frozenset(), 0)
    await coordinator.async_refresh()

    assert coordinator.last_update_success is False
    assert coordinator.last_parse == before


async def test_nothing_is_removable_while_the_last_update_failed(
    hass: HomeAssistant, mock_brunata_client, mock_meter, device_for_meter
):
    """A failed update leaves the coordinator on its previous data, so the
    check is normally still made against real meters. But if that data were
    ever empty at the same moment, every device the integration owns would
    look dismounted at once. Refusing while the last update failed costs one
    poll's wait and removes the possibility."""
    entry, device = await _setup_with_meter(
        hass, mock_brunata_client, mock_meter, device_for_meter
    )

    mock_brunata_client.async_get_meters = AsyncMock(
        side_effect=BrunataApiError("Brunata Online rate limit reached", 429)
    )
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert entry.runtime_data.last_update_success is False
    assert await async_remove_config_entry_device(hass, entry, device) is False


async def test_no_device_is_removable_when_the_entry_is_not_loaded(
    hass: HomeAssistant, mock_brunata_client, mock_meter, device_for_meter
):
    """Home Assistant does not require a loaded entry before calling the hook."""
    entry, device = await _setup_with_meter(
        hass, mock_brunata_client, mock_meter, device_for_meter
    )

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED

    # The premise: Home Assistant removes runtime_data on unload.
    assert not hasattr(entry, "runtime_data")

    assert await async_remove_config_entry_device(hass, entry, device) is False


# --- the polling schedule --------------------------------------------------


def test_the_poll_window_stays_inside_the_hour():
    """The three constants have to be picked together, and nothing said so."""
    times = []
    for jitter in range(_POLL_WINDOW_SPREAD_SECONDS):
        with patch(
            "custom_components.brunata._entry_jitter_seconds", return_value=jitter
        ):
            times.append(_jittered_poll_time("any-entry-id"))

    for minute, second in times:
        assert 0 <= minute <= 59, f"{minute}:{second} is not a clock time"
        assert 0 <= second <= 59, f"{minute}:{second} is not a clock time"

    # The window _jittered_poll_time()'s own docstring advertises. If the
    # constants move, that line moves with them.
    assert times[0] == (59, 15)
    assert times[-1] == (59, 44)


async def test_polling_is_driven_by_the_wall_clock(
    hass: HomeAssistant, mock_brunata_client, freezer: FrozenDateTimeFactory
):
    """The coordinator has no update_interval on purpose."""
    freezer.move_to("2026-08-27 10:00:00+00:00")
    entry = _entry(hass)
    jitter_minute, jitter_second = _jittered_poll_time(entry.entry_id)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data
    assert coordinator.update_interval is None

    calls_after_setup = mock_brunata_client.async_get_meters.call_count

    # Another minute, not another second, in case the entry's second is 0.
    off_schedule = dt_util.utcnow().replace(
        hour=10, minute=jitter_minute - 1, second=jitter_second, microsecond=0
    )
    freezer.move_to(off_schedule)
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert mock_brunata_client.async_get_meters.call_count == calls_after_setup

    # This entry's jittered (minute, second) is on the schedule.
    on_schedule = dt_util.utcnow().replace(
        hour=10, minute=jitter_minute, second=jitter_second, microsecond=0
    )
    freezer.move_to(on_schedule)
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert mock_brunata_client.async_get_meters.call_count == calls_after_setup + 1


async def test_unloading_stops_the_schedule(
    hass: HomeAssistant, mock_brunata_client, freezer: FrozenDateTimeFactory
):
    """The listener is registered through entry.async_on_unload, so an unloaded
    entry must stop polling. Without that, every reload leaves another timer
    calling into a coordinator nobody is listening to."""
    freezer.move_to("2026-08-27 10:00:00+00:00")
    entry = _entry(hass)
    jitter_minute, jitter_second = _jittered_poll_time(entry.entry_id)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    calls_after_unload = mock_brunata_client.async_get_meters.call_count

    on_schedule = dt_util.utcnow().replace(
        hour=10, minute=jitter_minute, second=jitter_second, microsecond=0
    )
    freezer.move_to(on_schedule)
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()

    assert mock_brunata_client.async_get_meters.call_count == calls_after_unload


# --- staying away only when Brunata asks -----------------------------------


async def test_unchanged_readings_do_not_slow_the_schedule(
    hass: HomeAssistant, mock_brunata_client, mock_meter, device_for_meter
):
    """The schedule is unconditional: every hour, whatever the payload said."""
    entry, _ = await _setup_with_meter(
        hass, mock_brunata_client, mock_meter, device_for_meter
    )
    coordinator = entry.runtime_data
    now = dt_util.utcnow()

    # Well past any threshold a backoff would plausibly use.
    for _ in range(12):
        await coordinator.async_refresh()
        assert coordinator.async_should_poll(now) is True


async def test_a_rate_limit_is_honoured_to_the_second(
    hass: HomeAssistant, mock_brunata_client, mock_meter, device_for_meter
):
    """429 is the one status where retrying quickly is actively harmful."""
    entry, _ = await _setup_with_meter(
        hass, mock_brunata_client, mock_meter, device_for_meter
    )
    coordinator = entry.runtime_data

    mock_brunata_client.async_get_meters = AsyncMock(
        side_effect=BrunataApiError("Brunata Online rate limit reached (429)", 429, 7200)
    )
    await coordinator.async_refresh()
    assert coordinator.last_update_success is False

    now = dt_util.utcnow()
    assert coordinator.async_should_poll(now + timedelta(hours=1)) is False
    assert coordinator.async_should_poll(now + timedelta(hours=3)) is True


async def test_a_rate_limit_without_retry_after_lets_the_next_tick_through(
    hass: HomeAssistant, mock_brunata_client, mock_meter, device_for_meter
):
    """The default backoff must clear the next scheduled poll, not land past it."""
    entry, _ = await _setup_with_meter(
        hass, mock_brunata_client, mock_meter, device_for_meter
    )
    coordinator = entry.runtime_data

    tick = dt_util.utcnow()
    mock_brunata_client.async_get_meters = AsyncMock(
        side_effect=BrunataApiError("Brunata Online rate limit reached (429)", 429)
    )
    await coordinator.async_refresh()

    # Well inside the backoff.
    assert coordinator.async_should_poll(tick + timedelta(minutes=30)) is False
    # The next hourly tick, measured from the one that failed.
    assert coordinator.async_should_poll(tick + timedelta(hours=1)) is True


@pytest.mark.parametrize("retry_after", [1e12, 8.64e13, 1e15, 1e300])
async def test_a_rate_limit_longer_than_a_day_is_capped(
    hass: HomeAssistant, mock_brunata_client, mock_meter, retry_after, device_for_meter
):
    """Retry-After is a number from the network."""
    entry, _ = await _setup_with_meter(
        hass, mock_brunata_client, mock_meter, device_for_meter
    )
    coordinator = entry.runtime_data

    mock_brunata_client.async_get_meters = AsyncMock(
        side_effect=BrunataApiError(
            "Brunata Online rate limit reached (429)", 429, retry_after
        )
    )
    await coordinator.async_refresh()

    now = dt_util.utcnow()
    assert coordinator.async_should_poll(now + timedelta(hours=23)) is False
    assert coordinator.async_should_poll(now + timedelta(hours=25)) is True


async def test_a_rate_limit_at_setup_survives_the_setup_retry(
    hass: HomeAssistant, mock_brunata_client, freezer: FrozenDateTimeFactory
):
    """Every setup retry builds a new coordinator, so the deadline must not live
    on the coordinator alone."""
    freezer.move_to("2026-08-27 10:00:00+00:00")
    entry = _entry(hass)
    mock_brunata_client.async_get_meters = AsyncMock(
        side_effect=BrunataApiError("Brunata Online rate limit reached (429)", 429, 7200)
    )
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert mock_brunata_client.async_get_meters.await_count == 1

    freezer.tick(timedelta(hours=1))
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert mock_brunata_client.async_get_meters.await_count == 1

    freezer.tick(timedelta(hours=1, minutes=1))
    mock_brunata_client.async_get_meters = AsyncMock(return_value={})
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


async def test_other_errors_do_not_hold_the_schedule(
    hass: HomeAssistant, mock_brunata_client, mock_meter, device_for_meter
):
    """Only 429 is a request to stay away. A 500 is Brunata having a bad day,
    and the next hourly poll is the right response to that."""
    entry, _ = await _setup_with_meter(
        hass, mock_brunata_client, mock_meter, device_for_meter
    )
    coordinator = entry.runtime_data

    mock_brunata_client.async_get_meters = AsyncMock(
        side_effect=BrunataApiError("Brunata Online server error (503)", 503)
    )
    await coordinator.async_refresh()

    assert coordinator.async_should_poll(dt_util.utcnow()) is True


# --- a rejected password ----------------------------------------------------


async def test_a_rejected_password_is_not_sent_every_hour(
    hass: HomeAssistant,
    mock_brunata_client,
    mock_meter,
    device_for_meter,
    freezer: FrozenDateTimeFactory,
):
    """One retry at the next poll, then once a day, and hourly after a success."""
    freezer.move_to("2026-08-27 10:00:00+00:00")
    entry, _ = await _setup_with_meter(
        hass, mock_brunata_client, mock_meter, device_for_meter
    )
    minute, second = _jittered_poll_time(entry.entry_id)
    freezer.move_to(f"2026-08-27 10:{minute}:{second}+00:00")
    client = mock_brunata_client

    async def _polled_hours(hours: int) -> list[int]:
        polled = []
        for hour in range(hours):
            before = client.async_get_meters.await_count
            async_fire_time_changed(hass, dt_util.utcnow())
            await hass.async_block_till_done()
            if client.async_get_meters.await_count > before:
                polled.append(hour)
            freezer.tick(timedelta(hours=1))
        return polled

    client.async_get_meters = AsyncMock(side_effect=BrunataAuthError("rejected"))
    assert await _polled_hours(50) == [0, 1, 25, 49]
    assert any(
        flow["context"]["source"] == "reauth"
        for flow in hass.config_entries.flow.async_progress()
    )

    # A mistaken rejection still heals without the user: next try is at hour 73.
    client.async_get_meters = AsyncMock(return_value={"12345": mock_meter})
    assert await _polled_hours(26) == [23, 24, 25]
    assert entry.runtime_data.login_retry_at is None


# --- the log level is not ours to set --------------------------------------


async def test_setup_does_not_touch_the_log_level(
    hass: HomeAssistant, mock_brunata_client
):
    """Setting up must leave custom_components.brunata's level alone."""
    logger = logging.getLogger("custom_components.brunata")
    original = logger.level
    try:
        logger.setLevel(logging.DEBUG)

        entry = _entry(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert logger.level == logging.DEBUG

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert logger.level == logging.DEBUG
    finally:
        logger.setLevel(original)


# --- abandoning setup must not leak the client -----------------------------


async def test_a_cancelled_setup_still_closes_the_client(
    hass: HomeAssistant, mock_brunata_client
):
    """asyncio.CancelledError is a BaseException, not an Exception."""
    entry = _entry(hass)

    with patch.object(
        BrunataDataUpdateCoordinator,
        "async_config_entry_first_refresh",
        side_effect=asyncio.CancelledError,
    ), pytest.raises(asyncio.CancelledError):
        await async_setup_entry(hass, entry)

    assert mock_brunata_client.async_close.called


# --- the email must never reach the log -----------------------------------

EMAIL = "Private.Person@example.com"


def _entry_from_1_6_6(hass: HomeAssistant, title: str) -> MockConfigEntry:
    """An entry as 1.6.6 and earlier stored it."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=title,
        unique_id=EMAIL.lower(),
        data={"email": EMAIL, "password": "password123"},
    )
    entry.add_to_hass(hass)
    return entry


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        (f"Brunata ({EMAIL})", "Brunata"),
        # The address was changed outside the title, or typed by the user.
        ("Brunata (old@example.com)", "Brunata"),
        (f"Home {EMAIL.upper()}", "Brunata"),
        # The user's own name is kept.
        ("Summer house", "Summer house"),
    ],
)
async def test_the_email_is_removed_from_an_existing_entry(
    hass: HomeAssistant, mock_brunata_client, title, expected
):
    entry = _entry_from_1_6_6(hass, title)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.title == expected
    assert entry.unique_id is None
    assert entry.data == {"email": EMAIL, "password": "password123"}


@pytest.mark.parametrize(
    "error",
    [
        None,
        BrunataAuthError(f"Brunata Online authentication failed: unknown user {EMAIL}"),
        BrunataConnectionError(f"Cannot reach Brunata Online: {EMAIL}"),
        BrunataApiError(f"Brunata Online returned error 1: {EMAIL}", 500),
        BrunataApiError("rate limit", 429, 7200),
        RuntimeError("unexpected"),
    ],
)
async def test_the_email_never_reaches_the_log(
    hass: HomeAssistant, mock_brunata_client, caplog, error
):
    """Every logger at DEBUG, through setup, a failed poll, reload and the
    login dialog. Home Assistant logs the title and the ConfigEntry itself."""
    caplog.set_level(logging.DEBUG)
    entry = _entry_from_1_6_6(hass, f"Brunata ({EMAIL})")

    mock_brunata_client.async_get_meters = AsyncMock(side_effect=error, return_value={})
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    # A failure while loaded.
    mock_brunata_client.async_get_meters = AsyncMock(return_value={})
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    if entry.state is ConfigEntryState.LOADED:
        mock_brunata_client.async_get_meters = AsyncMock(
            side_effect=error, return_value={}
        )
        for _ in range(4):
            await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()

    mock_brunata_client.async_get_meters = AsyncMock(side_effect=error, return_value={})
    await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "user"},
        data={"email": f"2{EMAIL}", "password": "password123"},
    )
    await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reconfigure", "entry_id": entry.entry_id},
        data={"email": f"3{EMAIL}", "password": "password123"},
    )
    await hass.async_block_till_done()
    logging.getLogger("test").debug("%r", entry)

    assert "brunata" in caplog.text
    assert "private.person" not in caplog.text.lower()
