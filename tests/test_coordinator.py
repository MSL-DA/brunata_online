"""Tests for how the coordinator translates API errors."""

import logging
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.brunata import BrunataDataUpdateCoordinator
from custom_components.brunata.api import (
    BrunataApiError,
    BrunataAuthError,
    BrunataConnectionError,
    ParseReport,
)
from custom_components.brunata.const import DOMAIN


@pytest.fixture
def coordinator(hass: HomeAssistant, mock_brunata_client):
    """A coordinator wired to the mocked client, without running setup."""
    entry = MockConfigEntry(
        domain=DOMAIN, data={"email": "test@example.com", "password": "password123"}
    )
    entry.add_to_hass(hass)
    return BrunataDataUpdateCoordinator(hass, entry, mock_brunata_client)


async def test_successful_update_returns_the_meters(
    coordinator, mock_brunata_client, mock_meter
):
    mock_brunata_client.async_get_meters = AsyncMock(
        return_value={"12345": mock_meter}
    )

    assert await coordinator._async_update_data() == {"12345": mock_meter}


async def test_auth_error_triggers_reauth(coordinator, mock_brunata_client):
    """ConfigEntryAuthFailed is what makes Home Assistant open the reauth
    flow; UpdateFailed would just retry forever with a dead password."""
    mock_brunata_client.async_get_meters = AsyncMock(
        side_effect=BrunataAuthError("credentials rejected")
    )

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


async def test_connection_error_keeps_last_known_values(
    coordinator, mock_brunata_client, mock_meter
):
    """A short outage must not blank the sensors, or their statistics get a gap
    for every hour Brunata is unreachable."""
    previous = {"12345": mock_meter}
    coordinator.data = previous
    mock_brunata_client.async_get_meters = AsyncMock(
        side_effect=BrunataConnectionError("down")
    )

    assert await coordinator._async_update_data() is previous


async def test_connection_error_on_first_update_fails(
    coordinator, mock_brunata_client
):
    """With no previous data there is nothing to keep, so the failure has to be
    surfaced — otherwise setup would 'succeed' with zero sensors."""
    coordinator.data = None
    mock_brunata_client.async_get_meters = AsyncMock(
        side_effect=BrunataConnectionError("down")
    )

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


async def test_api_error_fails_the_update(coordinator, mock_brunata_client, mock_meter):
    """Unlike a connection error, a bad response is not something waiting will
    fix, so it is reported rather than papered over with stale data."""
    coordinator.data = {"12345": mock_meter}
    mock_brunata_client.async_get_meters = AsyncMock(
        side_effect=BrunataApiError("Brunata Online rate limit reached", 429)
    )

    with pytest.raises(UpdateFailed, match="rate limit"):
        await coordinator._async_update_data()


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


async def test_a_lasting_connection_failure_is_logged_as_a_warning(
    coordinator, mock_brunata_client, mock_meter, caplog
):
    """One failed poll is common and stays at INFO; the third in a row is not."""
    caplog.set_level(logging.INFO, logger="custom_components.brunata")
    mock_brunata_client.async_get_meters = AsyncMock(
        return_value={"12345": mock_meter}
    )
    coordinator.data = await coordinator._async_update_data()

    mock_brunata_client.async_get_meters = AsyncMock(
        side_effect=BrunataConnectionError("down")
    )
    await coordinator._async_update_data()
    await coordinator._async_update_data()
    assert _warnings(caplog) == []

    await coordinator._async_update_data()
    assert len(_warnings(caplog)) == 1
    assert "3 polls in a row" in _warnings(caplog)[0]


async def test_the_warning_is_repeated_once_a_day_and_reset_by_success(
    coordinator,
    mock_brunata_client,
    mock_meter,
    caplog,
    freezer: FrozenDateTimeFactory,
):
    caplog.set_level(logging.INFO, logger="custom_components.brunata")
    ok = AsyncMock(return_value={"12345": mock_meter})
    down = AsyncMock(side_effect=BrunataConnectionError("down"))
    mock_brunata_client.async_get_meters = ok
    coordinator.data = await coordinator._async_update_data()

    mock_brunata_client.async_get_meters = down
    for _ in range(10):
        freezer.tick(timedelta(hours=1))
        await coordinator._async_update_data()
    assert len(_warnings(caplog)) == 1

    freezer.tick(timedelta(hours=24))
    await coordinator._async_update_data()
    assert len(_warnings(caplog)) == 2

    mock_brunata_client.async_get_meters = ok
    await coordinator._async_update_data()
    mock_brunata_client.async_get_meters = down
    await coordinator._async_update_data()
    await coordinator._async_update_data()
    assert len(_warnings(caplog)) == 2


async def test_a_manual_refresh_does_not_call_brunata_during_a_pause(
    coordinator, mock_brunata_client, mock_meter, freezer: FrozenDateTimeFactory
):
    """homeassistant.update_entity refreshes without asking async_should_poll()."""
    mock_brunata_client.async_get_meters = AsyncMock(
        side_effect=BrunataApiError("rate limit", 429, 7200)
    )
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    mock_brunata_client.async_get_meters = AsyncMock(return_value={"12345": mock_meter})
    with pytest.raises(UpdateFailed, match="rate-limited"):
        await coordinator._async_update_data()
    assert mock_brunata_client.async_get_meters.await_count == 0

    freezer.tick(timedelta(hours=2, seconds=1))
    assert await coordinator._async_update_data() == {"12345": mock_meter}


async def test_a_shorter_pause_does_not_replace_a_longer_one(coordinator):
    coordinator.async_start_rate_limit_pause(7200)
    until = coordinator.rate_limited_until
    coordinator.async_start_rate_limit_pause(60)
    assert coordinator.rate_limited_until == until


async def test_a_manual_refresh_does_not_send_a_rejected_password_again(
    coordinator, mock_brunata_client, mock_meter, freezer: FrozenDateTimeFactory
):
    """It still fails as an auth error, so the reauth dialog stays available."""
    mock_brunata_client.async_get_meters = AsyncMock(
        side_effect=BrunataAuthError("credentials rejected")
    )
    for _ in range(3):
        with pytest.raises(ConfigEntryAuthFailed, match="credentials rejected"):
            await coordinator._async_update_data()
    assert mock_brunata_client.async_get_meters.await_count == 1

    freezer.tick(timedelta(hours=1))
    mock_brunata_client.async_get_meters = AsyncMock(return_value={"12345": mock_meter})
    assert await coordinator._async_update_data() == {"12345": mock_meter}
    assert coordinator.is_login_paused is False


async def test_an_outage_during_the_retry_does_not_count_as_a_rejection(
    coordinator, mock_brunata_client, mock_meter, freezer: FrozenDateTimeFactory
):
    """Without an answer about the password, the next hourly poll tries again."""
    coordinator.data = {"12345": mock_meter}
    mock_brunata_client.async_get_meters = AsyncMock(
        side_effect=BrunataAuthError("credentials rejected")
    )
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()

    freezer.tick(timedelta(hours=1))
    mock_brunata_client.async_get_meters = AsyncMock(
        side_effect=BrunataConnectionError("down")
    )
    await coordinator._async_update_data()
    assert coordinator.async_should_poll(dt_util.utcnow()) is True


SERVER_ERROR = BrunataApiError("Brunata Online server error (503)", 503)


def _messages(caplog) -> str:
    return "\n".join(r.getMessage() for r in caplog.records)


async def test_a_lasting_server_error_is_an_outage(
    coordinator, mock_brunata_client, mock_meter, caplog
):
    """A 5xx keeps the values and is counted, mixed with connection errors or not."""
    caplog.set_level(logging.INFO, logger="custom_components.brunata")
    mock_brunata_client.async_get_meters = AsyncMock(return_value={"12345": mock_meter})
    await coordinator.async_refresh()

    mock_brunata_client.async_get_meters = AsyncMock(
        side_effect=[SERVER_ERROR, BrunataConnectionError("down"), SERVER_ERROR]
    )
    for _ in range(3):
        await coordinator.async_refresh()

    assert coordinator.data == {"12345": mock_meter}
    assert coordinator.consecutive_failures == 3
    assert coordinator.last_connection_error == "Brunata Online server error (503)"
    assert len(_warnings(caplog)) == 1
    assert "3 polls in a row" in _warnings(caplog)[0]
    assert "recovered" not in _messages(caplog)
    assert "answers again after" not in _messages(caplog)

    mock_brunata_client.async_get_meters = AsyncMock(return_value={"12345": mock_meter})
    await coordinator.async_refresh()
    assert "answers again after 3 failed polls" in _messages(caplog)


@pytest.mark.parametrize("outage", [SERVER_ERROR, BrunataConnectionError("down")])
async def test_an_outage_after_another_failure_is_not_logged_as_recovered(
    coordinator, mock_brunata_client, mock_meter, caplog, outage
):
    """Home Assistant logs a recovery whenever an update returns normally."""
    caplog.set_level(logging.INFO, logger="custom_components.brunata")
    mock_brunata_client.async_get_meters = AsyncMock(return_value={"12345": mock_meter})
    await coordinator.async_refresh()

    mock_brunata_client.async_get_meters = AsyncMock(
        side_effect=[BrunataApiError("endpoint not found", 404), outage]
    )
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    assert coordinator.last_update_success is False
    assert coordinator.consecutive_failures == 1
    assert coordinator.data == {"12345": mock_meter}
    assert "recovered" not in _messages(caplog)

    mock_brunata_client.async_get_meters = AsyncMock(return_value={"12345": mock_meter})
    await coordinator.async_refresh()
    assert "recovered" in _messages(caplog)


async def test_an_empty_meter_list_must_be_confirmed_by_the_next_poll(
    coordinator, mock_brunata_client, mock_meter, caplog, freezer: FrozenDateTimeFactory
):
    """One empty answer would otherwise make every sensor unavailable at once."""
    meters = {"12345": mock_meter}
    full = ParseReport(frozenset(), 1)
    empty = ParseReport(frozenset(), 0)

    async def _poll(answer, report):
        mock_brunata_client.async_get_meters = AsyncMock(return_value=answer)
        mock_brunata_client.last_parse_report.return_value = report
        await coordinator.async_refresh()

    await _poll(meters, full)
    # Two manual refreshes within minutes are not two polls.
    for _ in range(2):
        freezer.tick(timedelta(minutes=1))
        await _poll({}, empty)
        assert coordinator.data == meters
        assert coordinator.last_parse == full

    # A normal answer starts over.
    freezer.tick(timedelta(hours=1))
    await _poll(meters, full)
    freezer.tick(timedelta(hours=1))
    await _poll({}, empty)
    assert coordinator.data == meters
    assert _warnings(caplog) == []

    for _ in range(3):
        freezer.tick(timedelta(hours=1))
        await _poll({}, empty)
        assert coordinator.data == {}
    assert len(_warnings(caplog)) == 1
    assert "still lists no meters" in _warnings(caplog)[0]

    await _poll(meters, full)
    assert coordinator.data == meters


async def test_an_account_without_meters_is_not_warned_about(
    coordinator, mock_brunata_client, caplog, freezer: FrozenDateTimeFactory
):
    mock_brunata_client.last_parse_report.return_value = ParseReport(frozenset(), 0)
    for _ in range(3):
        await coordinator.async_refresh()
        freezer.tick(timedelta(hours=1))
    assert coordinator.data == {}
    assert _warnings(caplog) == []


async def test_an_empty_list_still_shows_that_the_login_works(
    coordinator, mock_brunata_client, mock_meter, freezer: FrozenDateTimeFactory
):
    """So a later rejection is tried again at the next poll, not the next day."""
    coordinator.data = {"12345": mock_meter}
    mock_brunata_client.async_get_meters = AsyncMock(
        side_effect=BrunataAuthError("credentials rejected")
    )
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()

    freezer.tick(timedelta(hours=1))
    mock_brunata_client.async_get_meters = AsyncMock(return_value={})
    mock_brunata_client.last_parse_report.return_value = ParseReport(frozenset(), 0)
    await coordinator._async_update_data()
    assert coordinator.login_retry_at is None
