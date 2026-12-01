"""Fixtures for Brunata integration tests."""

from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.helpers import device_registry as dr

from custom_components.brunata.api import BrunataMeter, ParseReport
from custom_components.brunata.const import DEVICE_ID_PREFIX, DOMAIN


# pytest-homeassistant's hass fixture loads custom_components/ by itself.


@pytest.fixture
def mock_brunata_client():
    """Patch the API client in both places the integration constructs one."""
    with (
        patch(
            "custom_components.brunata.BrunataApiClient", autospec=True
        ) as setup_client_class,
        patch(
            "custom_components.brunata.config_flow.BrunataApiClient", autospec=True
        ) as config_flow_client_class,
    ):
        client = setup_client_class.return_value
        config_flow_client_class.return_value = client
        # The integration builds its client through the async factory.
        setup_client_class.async_create = AsyncMock(return_value=client)
        config_flow_client_class.async_create = AsyncMock(return_value=client)

        client.async_get_meters = AsyncMock(return_value={})
        client.async_validate_credentials = AsyncMock(return_value=None)
        client.async_close = AsyncMock(return_value=None)
        # 1, not 0: Brunata answered with something. Tests that model an empty
        # answer set 0 explicitly.
        client.last_parse_report = MagicMock(
            return_value=ParseReport(frozenset(), 1)
        )

        yield client


@pytest.fixture
def device_for_meter():
    """Find a meter's device without device_registry.async_get_device()."""

    def _find(hass, entry, meter_id: str):
        registry = dr.async_get(hass)
        identifier = (DOMAIN, f"{DEVICE_ID_PREFIX}{meter_id}")
        for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
            if identifier in device.identifiers:
                return device
        return None

    return _find


@pytest.fixture
def mock_meter():
    """A single meter with a reading, as the API layer would return it."""
    return BrunataMeter(
        meter_id="12345",
        meter_no="M12345",
        meter_type="Water",
        meter_type_code=2,
        unit="m3",
        value=100.5,
        reading_date=date(2024, 1, 1),
        mounting_date=datetime(2018, 10, 23, 14, 10, tzinfo=UTC),
        decimals=3,
        transmitting=True,
    )
