"""Test Brunata sensor."""

import logging
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.components.sensor import (
    DOMAIN as SENSOR_DOMAIN,
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfEnergy, UnitOfVolume
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry, mock_restore_cache

from homeassistant.util import dt as dt_util

from custom_components.brunata.allocator_total import (
    AllocatorReadings,
    AllocatorTotalData,
    BrunataAllocatorTotalSensor,
)
from custom_components.brunata.api import (
    BASE_URL,
    BrunataApiError,
    BrunataConnectionError,
    ParseReport,
)
from custom_components.brunata.api.const import SUPPORTED_METER_TYPES
from custom_components.brunata import async_remove_config_entry_device
from custom_components.brunata.const import ALLOCATOR_TOTAL_DEVICE_SUFFIX, DOMAIN
from custom_components.brunata.sensor import (
    ANNUAL_RESET_METER_TYPES,
    BrunataRestoredData,
    BrunataSensor,
    _consumption_shows_reset,
    _is_cumulative_unit,
)


def _make_entity(coordinator, meter):
    """Build a BrunataSensor without going through CoordinatorEntity.__init__."""
    with patch(
        "homeassistant.helpers.update_coordinator.CoordinatorEntity.__init__",
        return_value=None,
    ):
        entity = BrunataSensor(coordinator, meter)
    entity.coordinator = coordinator
    return entity


async def _restore(entity, last_state, last_extra=None):
    """Run async_added_to_hass() against a given previous state."""
    with patch(
        "homeassistant.helpers.update_coordinator.CoordinatorEntity.async_added_to_hass",
        AsyncMock(),
    ), patch.object(
        entity, "async_get_last_state", AsyncMock(return_value=last_state)
    ), patch.object(
        entity, "async_get_last_extra_data", AsyncMock(return_value=last_extra)
    ):
        await entity.async_added_to_hass()


async def test_a_reported_meter_becomes_a_consumption_sensor(
    hass: HomeAssistant, mock_brunata_client, mock_meter
):
    """Setting the entry up turns the one meter Brunata reports into an entity."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": "test@example.com", "password": "password123"},
    )
    entry.add_to_hass(hass)
    mock_brunata_client.async_get_meters = AsyncMock(
        return_value={"12345": mock_meter}
    )

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    entity_id = er.async_get(hass).async_get_entity_id(
        SENSOR_DOMAIN, DOMAIN, "brunata_12345_consumption"
    )
    assert entity_id is not None

    state = hass.states.get(entity_id)
    assert state.attributes["friendly_name"] == "Water (12345) Consumption"
    # Always an ISO string, whether the value came from the API or from a
    # restored state after a restart.
    assert state.attributes["reading_date"] == "2024-01-01"


# --- latest reading time (issue #89) ---------------------------------------

_READ_AT = datetime(2026, 10, 10, 23, 50, tzinfo=UTC)


async def _setup_reading_time(hass, mock_brunata_client, meter):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": "test@example.com", "password": "password123"},
    )
    entry.add_to_hass(hass)
    mock_brunata_client.async_get_meters = AsyncMock(return_value={"12345": meter})
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        SENSOR_DOMAIN, DOMAIN, "brunata_12345_reading_time"
    )
    assert entity_id is not None
    return entry, registry, entity_id


async def test_each_meter_gets_a_reading_time_sensor(
    hass: HomeAssistant, mock_brunata_client, mock_meter
):
    """The full timestamp, as a diagnostic entity on the meter's own device,
    next to the consumption sensor rather than instead of its attribute."""
    meter = replace(mock_meter, reading_time=_READ_AT)
    _, registry, entity_id = await _setup_reading_time(
        hass, mock_brunata_client, meter
    )

    state = hass.states.get(entity_id)
    assert state.state == "2026-10-10T23:50:00+00:00"
    assert state.attributes["device_class"] == SensorDeviceClass.TIMESTAMP
    assert state.attributes["friendly_name"] == "Water (12345) Latest reading"

    entry = registry.async_get(entity_id)
    assert entry.entity_category is EntityCategory.DIAGNOSTIC
    # Enabled from the start.
    assert entry.disabled_by is None

    consumption_id = registry.async_get_entity_id(
        SENSOR_DOMAIN, DOMAIN, "brunata_12345_consumption"
    )
    assert registry.async_get(consumption_id).device_id == entry.device_id
    # The day-only attribute is unchanged.
    assert hass.states.get(consumption_id).attributes["reading_date"] == "2024-01-01"


async def test_the_reading_time_follows_new_readings_and_keeps_the_last(
    hass: HomeAssistant, mock_brunata_client, mock_meter
):
    meter = replace(mock_meter, reading_time=_READ_AT)
    entry, _, entity_id = await _setup_reading_time(
        hass, mock_brunata_client, meter
    )
    coordinator = entry.runtime_data

    later = datetime(2026, 10, 11, 1, 53, tzinfo=UTC)
    mock_brunata_client.async_get_meters = AsyncMock(
        return_value={"12345": replace(meter, reading_time=later)}
    )
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "2026-10-11T01:53:00+00:00"

    # A poll without a usable time leaves the last one in place.
    mock_brunata_client.async_get_meters = AsyncMock(
        return_value={"12345": replace(meter, reading_time=None)}
    )
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "2026-10-11T01:53:00+00:00"


async def test_the_reading_time_goes_unavailable_with_its_meter(
    hass: HomeAssistant, mock_brunata_client, mock_meter
):
    """Both sensors on a meter go unavailable together, for the same reason."""
    meter = replace(mock_meter, reading_time=_READ_AT)
    entry, _, entity_id = await _setup_reading_time(
        hass, mock_brunata_client, meter
    )

    mock_brunata_client.async_get_meters = AsyncMock(return_value={})
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get(entity_id).state == "unavailable"


async def test_sensor_unit_is_normalised(mock_meter):
    """A unit reported with unexpected casing must still resolve to the
    canonical Home Assistant unit. Passing the raw string through would give
    e.g. device_class 'energy' with unit 'KWH', which HA rejects and whose
    long term statistics are then discarded."""
    coordinator = MagicMock()
    coordinator.data = {"12345": mock_meter}

    for raw_unit, expected_unit, expected_class in (
        ("KWH", UnitOfEnergy.KILO_WATT_HOUR, SensorDeviceClass.ENERGY),
        ("kWh", UnitOfEnergy.KILO_WATT_HOUR, SensorDeviceClass.ENERGY),
        ("l", UnitOfVolume.LITERS, SensorDeviceClass.WATER),
        ("m3", UnitOfVolume.CUBIC_METERS, SensorDeviceClass.WATER),
        ("m³", UnitOfVolume.CUBIC_METERS, SensorDeviceClass.WATER),
    ):
        entity = _make_entity(coordinator, replace(mock_meter, unit=raw_unit))
        assert entity.native_unit_of_measurement == expected_unit
        assert entity.device_class == expected_class

    # An unrecognised unit is passed through, but must not claim a device
    # class HA would then reject.
    entity = _make_entity(coordinator, replace(mock_meter, unit="widgets"))
    assert entity.native_unit_of_measurement == "widgets"
    assert entity.device_class is None


async def test_sensor_allocator_unit_is_passed_through_verbatim(mock_meter):
    """Heat cost allocators report "units", which has no Home Assistant
    equivalent and is passed straight through.
    """
    coordinator = MagicMock()
    coordinator.data = {"12345": mock_meter}
    mock_meter = replace(mock_meter, meter_type="Radiator", meter_type_code=1)

    for raw_unit in ("units", "Units"):
        entity = _make_entity(coordinator, replace(mock_meter, unit=raw_unit))
        assert entity.native_unit_of_measurement == raw_unit
        assert entity.device_class is None

    # A meter without a usable unit never gets here; see
    # test_a_meter_whose_unit_cannot_be_resolved_is_skipped in test_api.py.


async def test_sensor_display_precision_comes_from_the_api(mock_meter):
    """Brunata states a precision per meter, and outside heat cost allocators
    the sensor uses it — 3 for water matches the three decimals in the reading.
    Allocators are covered by test_heat_cost_allocators_show_one_decimal."""
    coordinator = MagicMock()
    coordinator.data = {"12345": mock_meter}

    # Only the unit and decimals decide the precision, not the meter type.
    for raw_unit, decimals in (("m3", 3), ("kWh", 2)):
        entity = _make_entity(
            coordinator,
            replace(mock_meter, unit=raw_unit, decimals=decimals),
        )
        assert entity.suggested_display_precision == decimals


async def test_sensor_display_precision_falls_back_to_the_unit(mock_meter):
    """decimals is optional. Without it the unit decides, so a meter Brunata
    describes incompletely still gets a sensible number of digits rather than
    none at all.
    """
    coordinator = MagicMock()
    coordinator.data = {"12345": mock_meter}

    # Dal is in Brunata's table and in no UNIT_MAP entry, so it reaches the
    # last branch. Allocator units never do: they are decided before decimals.
    for raw_unit, expected_precision in (
        ("Dal", 0),
        ("m3", 3),
        ("l", 3),
        ("kWh", 2),
    ):
        entity = _make_entity(
            coordinator,
            replace(mock_meter, unit=raw_unit, decimals=None),
        )
        assert entity.suggested_display_precision == expected_precision


@pytest.mark.parametrize("decimals", [0, None])
@pytest.mark.parametrize("raw_unit", ["units", "Doprimo units"])
async def test_heat_cost_allocators_show_one_decimal(mock_meter, raw_unit, decimals):
    """Brunata sends decimals 0 for heat cost allocators, but the reading
    carries one decimal (110.9), so allocator units always show one.
    """
    coordinator = MagicMock()
    coordinator.data = {"12345": mock_meter}

    entity = _make_entity(
        coordinator,
        replace(mock_meter, unit=raw_unit, decimals=decimals, value=110.9),
    )

    assert entity.suggested_display_precision == 1


@pytest.mark.parametrize(
    ("raw_unit", "expected_unit", "expected_class"),
    [
        # Every consumption unit in Brunata's live measurementUnit table that
        # Home Assistant has a constant for. Spelled exactly as Brunata does.
        ("m³", UnitOfVolume.CUBIC_METERS, SensorDeviceClass.WATER),
        ("liter", UnitOfVolume.LITERS, SensorDeviceClass.WATER),
        ("Wh", UnitOfEnergy.WATT_HOUR, SensorDeviceClass.ENERGY),
        ("kWh", UnitOfEnergy.KILO_WATT_HOUR, SensorDeviceClass.ENERGY),
        ("MWh", UnitOfEnergy.MEGA_WATT_HOUR, SensorDeviceClass.ENERGY),
        ("J", UnitOfEnergy.JOULE, SensorDeviceClass.ENERGY),
        ("kJ", UnitOfEnergy.KILO_JOULE, SensorDeviceClass.ENERGY),
        ("MJ", UnitOfEnergy.MEGA_JOULE, SensorDeviceClass.ENERGY),
        ("GJ", UnitOfEnergy.GIGA_JOULE, SensorDeviceClass.ENERGY),
        ("Kcal", UnitOfEnergy.KILO_CALORIE, SensorDeviceClass.ENERGY),
        ("Mcal", UnitOfEnergy.MEGA_CALORIE, SensorDeviceClass.ENERGY),
        ("GCal", UnitOfEnergy.GIGA_CALORIE, SensorDeviceClass.ENERGY),
    ],
)
async def test_sensor_maps_the_units_brunata_actually_reports(
    mock_meter, raw_unit, expected_unit, expected_class
):
    """Sending Brunata's own spelling straight to Home Assistant would give an
    invalid unit for the device class, and the sensor's Long Term Statistics
    would be discarded — which is exactly what happened to the water meters."""
    coordinator = MagicMock()
    coordinator.data = {"12345": mock_meter}

    entity = _make_entity(coordinator, replace(mock_meter, unit=raw_unit))
    assert entity.native_unit_of_measurement == expected_unit
    assert entity.device_class == expected_class


@pytest.mark.parametrize(
    "raw_unit", ["Btu", "Dal", "Doprimo units", "m³ per hour"]
)
async def test_sensor_unmappable_units_claim_no_device_class(mock_meter, raw_unit):
    """Anything outside the supported water/energy/allocator units passes
    through without a device class. Claiming one Home Assistant would reject
    is worse than claiming none."""
    entity = _make_entity(MagicMock(), replace(mock_meter, unit=raw_unit))

    assert entity.native_unit_of_measurement == raw_unit
    assert entity.device_class is None


async def test_sensor_reset_detection(mock_meter):
    """Heat cost allocators are zeroed on 1 January, so a decrease across the
    turn of the year is accepted. A mid-year decrease is not: with no
    replacement to point at, it is a glitch, and the cached value stands."""
    mock_meter = replace(mock_meter, meter_type="Radiator", meter_type_code=1, unit="units")

    coordinator = MagicMock()
    coordinator.data = {"12345": mock_meter}
    entity = _make_entity(coordinator, mock_meter)

    # Last reading of the accounting year.
    coordinator.data = {"12345": replace(mock_meter, value=4820.0, reading_date=date(2024, 12, 20))}
    entity._apply_latest_reading()
    assert entity.native_value == 4820.0

    # Decrease outside the reset window — must be rejected as a glitch.
    coordinator.data = {"12345": replace(mock_meter, value=10.0, reading_date=date(2024, 6, 15))}
    entity._apply_latest_reading()
    assert entity.native_value == 4820.0

    # The 1 January reset — must be accepted.
    coordinator.data = {"12345": replace(mock_meter, value=0.0, reading_date=date(2025, 1, 1))}
    entity._apply_latest_reading()
    assert entity.native_value == 0.0
    assert entity.extra_state_attributes["reading_date"] == "2025-01-01"


async def test_sensor_reset_accepted_when_first_reading_arrives_late(mock_meter):
    """The first reading after the 1 January reset is not necessarily dated
    1 January. Matching only 31 Dec / 1 Jan rejected those, and since the
    cached value is never lowered the sensor then stayed frozen at the
    pre-reset value for the rest of the year.
    """
    mock_meter = replace(mock_meter, meter_type="Radiator", meter_type_code=1, unit="units")

    coordinator = MagicMock()
    coordinator.data = {"12345": mock_meter}

    # Mid-January: inside the December/January window.
    entity = _make_entity(coordinator, mock_meter)
    coordinator.data = {"12345": replace(mock_meter, value=4820.0, reading_date=date(2024, 12, 20))}
    entity._apply_latest_reading()
    coordinator.data = {"12345": replace(mock_meter, value=11.0, reading_date=date(2025, 1, 17))}
    entity._apply_latest_reading()
    assert entity.native_value == 11.0

    # February: outside the window, but the calendar year has advanced since
    # the last accepted reading, which is the reliable signal.
    entity = _make_entity(coordinator, mock_meter)
    coordinator.data = {"12345": replace(mock_meter, value=4820.0, reading_date=date(2024, 12, 20))}
    entity._apply_latest_reading()
    coordinator.data = {"12345": replace(mock_meter, value=11.0, reading_date=date(2025, 2, 3))}
    entity._apply_latest_reading()
    assert entity.native_value == 11.0


async def test_january_glitch_within_the_same_year_is_rejected(mock_meter):
    """The month window used to be checked even when the previous reading date
    was known, which made it wider than intended: a fall on 20 January, with
    the last accepted reading dated 12 January of the *same* year, was adopted
    as an annual reset even though no year boundary had been crossed. The
    calendar year is the signal; the window is only a stand-in for not having
    one."""
    meter = replace(mock_meter, meter_type="Radiator", meter_type_code=1, unit="units")

    coordinator = MagicMock()
    coordinator.data = {"12345": meter}
    entity = _make_entity(coordinator, meter)

    coordinator.data = {
        "12345": replace(meter, value=140.0, reading_date=date(2026, 1, 12))
    }
    entity._apply_latest_reading()
    assert entity.native_value == 140.0

    coordinator.data = {
        "12345": replace(meter, value=0.0, reading_date=date(2026, 1, 20))
    }
    entity._apply_latest_reading()
    assert entity.native_value == 140.0


async def test_january_window_still_applies_without_a_previous_date(mock_meter):
    """The fallback has to keep working. A state restored from before the
    reading date was recorded has no previous date to compare against, and
    that is exactly the case the window exists for.
    """
    meter = replace(mock_meter, meter_type="Radiator", meter_type_code=1, unit="units")

    coordinator = MagicMock()
    coordinator.data = {
        "12345": replace(meter, value=11.0, reading_date=date(2026, 1, 17))
    }
    entity = _make_entity(coordinator, meter)

    # No reading_date attribute, so nothing seeds the baseline.
    await _restore(entity, MagicMock(state="4820.0", attributes={}), None)

    assert entity.native_value == 11.0
    # And the accepted reading becomes the baseline, so the window is not
    # consulted again next time.
    assert entity._last_reading_day == date(2026, 1, 17)


async def test_an_undated_reading_does_not_reopen_the_january_window(mock_meter):
    """An accepted reading without a date must not clear the year baseline."""
    meter = replace(mock_meter, meter_type="Radiator", meter_type_code=1, unit="units")

    coordinator = MagicMock()
    coordinator.data = {"12345": meter}
    entity = _make_entity(coordinator, meter)

    coordinator.data = {
        "12345": replace(meter, value=4820.0, reading_date=date(2025, 12, 20))
    }
    entity._apply_latest_reading()
    assert entity._last_reading_day == date(2025, 12, 20)

    # A reading Brunata sent with no usable readingDate. The value is fresher,
    # so it is taken; the baseline is not something it can speak to.
    coordinator.data = {
        "12345": replace(meter, value=4830.0, reading_date=None)
    }
    entity._apply_latest_reading()
    assert entity.native_value == 4830.0
    assert entity._last_reading_day == date(2025, 12, 20)
    assert entity.extra_state_attributes["reading_date"] == "2025-12-20"

    # 31 December of the same year: inside the fallback window, but no year
    # boundary has been crossed, so it is a glitch.
    coordinator.data = {
        "12345": replace(meter, value=3.0, reading_date=date(2025, 12, 31))
    }
    entity._apply_latest_reading()
    assert entity.native_value == 4830.0

    # And the year rule still works afterwards.
    coordinator.data = {
        "12345": replace(meter, value=3.0, reading_date=date(2026, 1, 4))
    }
    entity._apply_latest_reading()
    assert entity.native_value == 3.0


async def test_every_annually_reset_type_is_a_supported_type():
    """The two sets number the same thing and live in different files."""
    assert ANNUAL_RESET_METER_TYPES <= SUPPORTED_METER_TYPES


# Every energy unit in Brunata's table, as Brunata spells it. Issue #93 did not
# show which one a heat meter reports.
_BRUNATA_ENERGY_UNITS = (
    ("Wh", UnitOfEnergy.WATT_HOUR),
    ("kWh", UnitOfEnergy.KILO_WATT_HOUR),
    ("MWh", UnitOfEnergy.MEGA_WATT_HOUR),
    ("J", UnitOfEnergy.JOULE),
    ("kJ", UnitOfEnergy.KILO_JOULE),
    ("MJ", UnitOfEnergy.MEGA_JOULE),
    ("GJ", UnitOfEnergy.GIGA_JOULE),
    ("Kcal", UnitOfEnergy.KILO_CALORIE),
    ("Mcal", UnitOfEnergy.MEGA_CALORIE),
    ("GCal", UnitOfEnergy.GIGA_CALORIE),
)


@pytest.mark.parametrize(("raw_unit", "expected_unit"), _BRUNATA_ENERGY_UNITS)
async def test_heat_meter_in_an_energy_unit_is_an_energy_sensor(
    mock_meter, raw_unit, expected_unit
):
    """A heat meter (meterType 6, issue #93) in any energy unit Brunata can
    send becomes an energy sensor that only counts up.
    """
    meter = replace(
        mock_meter,
        meter_type="Energy",
        meter_type_code=6,
        unit=raw_unit,
        decimals=None,
    )
    entity = _make_entity(MagicMock(), meter)

    assert entity.native_unit_of_measurement == expected_unit
    assert entity.device_class == SensorDeviceClass.ENERGY
    assert entity.state_class == SensorStateClass.TOTAL
    assert entity.suggested_display_precision == 2
    assert entity._resets_annually is False


async def test_heat_meter_in_btu_gets_the_cautious_default(mock_meter):
    """Btu is the one energy unit in Brunata's table that Home Assistant has
    no constant for. A heat meter reporting it gets the same treatment as any
    unrecognised unit: no device class, and not summed into statistics. See
    _is_cumulative_unit()."""
    meter = replace(mock_meter, meter_type="Energy", meter_type_code=6, unit="Btu")
    entity = _make_entity(MagicMock(), meter)

    assert entity.native_unit_of_measurement == "Btu"
    assert entity.device_class is None
    assert entity.state_class == SensorStateClass.MEASUREMENT


async def test_january_window_is_not_consulted_once_a_date_is_known(mock_meter):
    """The other half: with a baseline in hand, only the year rule applies."""
    meter = replace(mock_meter, meter_type="Radiator", meter_type_code=1, unit="units")
    entity = _make_entity(MagicMock(), meter)

    entity._last_reading_day = None
    assert entity._is_annual_reset(date(2026, 1, 17)) is True
    assert entity._is_annual_reset(date(2026, 6, 14)) is False

    entity._last_reading_day = date(2026, 1, 12)
    assert entity._is_annual_reset(date(2026, 1, 17)) is False
    assert entity._is_annual_reset(date(2027, 1, 17)) is True


@pytest.mark.parametrize(
    "meter_type", ["Radiator", "Heat cost allocator", "Allocator", "1"]
)
async def test_annual_reset_follows_the_code_not_the_resolved_name(
    mock_meter, meter_type
):
    """meterType 1 is zeroed on 1 January whatever the lookup table calls it."""
    meter = replace(
        mock_meter, meter_type=meter_type, meter_type_code=1, unit="units"
    )

    coordinator = MagicMock()
    coordinator.data = {"12345": meter}
    entity = _make_entity(coordinator, meter)
    assert entity._resets_annually is True

    coordinator.data = {
        "12345": replace(meter, value=4820.0, reading_date=date(2025, 12, 20))
    }
    entity._apply_latest_reading()

    coordinator.data = {
        "12345": replace(meter, value=3.0, reading_date=date(2026, 1, 3))
    }
    entity._apply_latest_reading()

    assert entity.native_value == 3.0


async def test_a_water_meter_named_radiator_does_not_reset_annually(mock_meter):
    """The other half of the same rule."""
    meter = replace(
        mock_meter, meter_type="Radiator", meter_type_code=2, unit="m3"
    )

    coordinator = MagicMock()
    coordinator.data = {"12345": meter}
    entity = _make_entity(coordinator, meter)
    assert entity._resets_annually is False

    coordinator.data = {
        "12345": replace(meter, value=312.5, reading_date=date(2025, 12, 20))
    }
    entity._apply_latest_reading()

    coordinator.data = {
        "12345": replace(meter, value=0.4, reading_date=date(2026, 1, 3))
    }
    entity._apply_latest_reading()

    assert entity.native_value == 312.5


async def test_an_unidentified_meter_type_does_not_reset_annually(mock_meter):
    """meter_type_code is None when the payload's meterType could not be read."""
    meter = replace(
        mock_meter, meter_type="Radiator", meter_type_code=None, unit="units"
    )
    entity = _make_entity(MagicMock(), meter)

    assert entity._resets_annually is False


async def test_sensor_isolated_decrease_rejected_as_glitch(mock_meter):
    """A one-off decrease is an API glitch: the next reading is back where it
    belongs. Accepting it would show a false fall and then a false spike."""
    mock_meter = replace(mock_meter, meter_type="Water", meter_type_code=2, unit="m3")

    coordinator = MagicMock()
    coordinator.data = {"12345": mock_meter}
    entity = _make_entity(coordinator, mock_meter)

    coordinator.data = {"12345": replace(mock_meter, value=312.5, reading_date=date(2025, 1, 2))}
    entity._apply_latest_reading()
    assert entity.native_value == 312.5

    coordinator.data = {"12345": replace(mock_meter, value=0.0, reading_date=date(2025, 1, 3))}
    entity._apply_latest_reading()
    assert entity.native_value == 312.5

    coordinator.data = {"12345": replace(mock_meter, value=313.0, reading_date=date(2025, 1, 4))}
    entity._apply_latest_reading()
    assert entity.native_value == 313.0

    # The glitch left no trace that could later be mistaken for a reset.
    assert entity.native_value == 313.0


async def test_sensor_accepts_reset_when_meter_number_changes(mock_meter):
    """A replaced meter starts over from zero. The meter number identifies the
    physical device, so a change is proof enough on its own — any meter type,
    any time of year."""
    mock_meter = replace(
        mock_meter, meter_type="Water", meter_type_code=2, unit="m3", meter_no="M12345"
    )

    coordinator = MagicMock()
    coordinator.data = {"12345": mock_meter}
    entity = _make_entity(coordinator, mock_meter)

    coordinator.data = {"12345": replace(mock_meter, value=312.5, reading_date=date(2025, 6, 1))}
    entity._apply_latest_reading()
    assert entity.native_value == 312.5

    # Same meter_id, new physical meter, mid-year.
    coordinator.data = {
        "12345": replace(
            mock_meter, meter_no="M99999", value=0.4, reading_date=date(2025, 6, 20)
        )
    }
    entity._apply_latest_reading()
    assert entity.native_value == 0.4
    assert entity._meter_no == "M99999"


async def test_sensor_accepts_reset_when_mounting_date_changes(mock_meter):
    """Brunata states when a meter was installed. A new mounting date is a
    replacement reported as fact, so the decrease needs no corroboration —
    even if the meter number were somehow reused."""
    mock_meter = replace(mock_meter, meter_type="Water", meter_type_code=2, unit="m3")

    coordinator = MagicMock()
    coordinator.data = {"12345": mock_meter}
    entity = _make_entity(coordinator, mock_meter)

    coordinator.data = {
        "12345": replace(mock_meter, value=312.5, reading_date=date(2025, 6, 1))
    }
    entity._apply_latest_reading()
    assert entity.native_value == 312.5

    replaced = replace(
        mock_meter,
        value=0.4,
        reading_date=date(2025, 6, 20),
        mounting_date=datetime(2025, 6, 19, 9, 0, tzinfo=UTC),
    )
    coordinator.data = {"12345": replaced}
    entity._apply_latest_reading()

    assert entity.native_value == 0.4
    assert entity._mounting_date == replaced.mounting_date


@pytest.mark.parametrize(
    "missing",
    [{"mounting_date": None}, {"meter_no": None}],
    ids=["mounting_date", "meter_no"],
)
async def test_a_missing_identifier_is_not_a_replacement(mock_meter, missing):
    """A poll without a mounting date or meter number says nothing about which
    device is on the wall.
    """
    mock_meter = replace(mock_meter, meter_type="Water", meter_type_code=2, unit="m3")

    coordinator = MagicMock()
    coordinator.data = {"12345": mock_meter}
    entity = _make_entity(coordinator, mock_meter)

    coordinator.data = {
        "12345": replace(mock_meter, value=312.5, reading_date=date(2025, 6, 1))
    }
    entity._apply_latest_reading()

    coordinator.data = {
        "12345": replace(
            mock_meter, value=0.4, reading_date=date(2025, 6, 20), **missing
        )
    }
    entity._apply_latest_reading()

    assert entity.native_value == 312.5


async def test_an_accepted_reading_without_identifiers_keeps_the_baseline(mock_meter):
    """An increase is accepted whatever it carries, but a missing meter number
    or mounting date must not replace the stored one.
    """
    mock_meter = replace(
        mock_meter, meter_type="Water", meter_type_code=2, unit="m3", meter_no="M12345"
    )

    coordinator = MagicMock()
    coordinator.data = {"12345": mock_meter}
    entity = _make_entity(coordinator, mock_meter)

    coordinator.data = {
        "12345": replace(
            mock_meter,
            value=312.5,
            reading_date=date(2025, 6, 1),
            meter_no=None,
            mounting_date=None,
        )
    }
    entity._apply_latest_reading()

    assert entity.native_value == 312.5
    assert entity._meter_no == "M12345"
    assert entity._mounting_date == mock_meter.mounting_date

    # The real replacement, weeks later, is still recognised.
    replaced = replace(
        mock_meter,
        value=0.4,
        reading_date=date(2025, 6, 20),
        mounting_date=datetime(2025, 6, 19, 9, 0, tzinfo=UTC),
    )
    coordinator.data = {"12345": replaced}
    entity._apply_latest_reading()

    assert entity.native_value == 0.4
    assert entity._mounting_date == replaced.mounting_date


async def test_sensor_unexplained_decrease_is_rejected(mock_meter):
    """Neither a replacement nor an annual reset, and only one reading. The
    cached value stands and a warning is logged."""
    mock_meter = replace(mock_meter, meter_type="Water", meter_type_code=2, unit="m3")

    coordinator = MagicMock()
    coordinator.data = {"12345": mock_meter}
    entity = _make_entity(coordinator, mock_meter)
    entity._apply_latest_reading()

    coordinator.data = {
        "12345": replace(mock_meter, value=312.5, reading_date=date(2025, 6, 1))
    }
    entity._apply_latest_reading()

    for day, value in ((20, 0.0), (21, 0.3), (22, 0.7)):
        coordinator.data = {
            "12345": replace(mock_meter, value=value, reading_date=date(2025, 6, day))
        }
        entity._apply_latest_reading()
        assert entity.native_value == 312.5


async def test_sensor_decrease_without_reading_date_is_ignored(mock_meter):
    """A reading can arrive without a parseable readingDate. It cannot be
    placed in the calendar year, so an annual reset cannot be recognised and
    the value must be dropped — not crash the coordinator callback."""
    mock_meter = replace(mock_meter, meter_type="Radiator", meter_type_code=1, unit="units")

    coordinator = MagicMock()
    coordinator.data = {"12345": mock_meter}
    entity = _make_entity(coordinator, mock_meter)

    coordinator.data = {"12345": replace(mock_meter, value=4820.0, reading_date=date(2024, 12, 20))}
    entity._apply_latest_reading()

    coordinator.data = {"12345": replace(mock_meter, value=0.0, reading_date=None)}
    entity._apply_latest_reading()
    assert entity.native_value == 4820.0


async def test_sensor_restores_last_state_before_coordinator_has_data(
    hass: HomeAssistant, mock_brunata_client, mock_meter
):
    """A restarted/reloaded sensor must restore its last reading and stay
    available even if the coordinator has not delivered a fresh reading yet —
    this is the exact gap async_added_to_hass()'s restore closes."""
    # Device "Water (12345)" + entity name "Consumption".
    entity_id = "sensor.water_12345_consumption"
    mock_restore_cache(
        hass,
        [State(entity_id, "500.0", {"reading_date": "2024-12-31"})],
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "email": "test@example.com",
            "password": "password123",
        },
    )
    entry.add_to_hass(hass)

    # No fresh reading available yet at startup, so only the restored state
    # can give the entity a value.
    mock_brunata_client.async_get_meters = AsyncMock(
        return_value={"12345": replace(mock_meter, value=None, reading_date=None)}
    )

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == "500.0"
    assert state.attributes["reading_date"] == "2024-12-31"


async def test_sensor_restore_edge_cases(mock_meter):
    """async_added_to_hass must tolerate a missing, unknown/unavailable, or
    non-numeric previous state without raising, and only accept a genuinely
    valid numeric state."""
    coordinator = MagicMock()
    coordinator.data = {"12345": mock_meter}
    # No fresh reading, so only the restored state can set the value.
    coordinator.data = {"12345": replace(mock_meter, value=None, reading_date=None)}

    # No previous state at all (e.g. first ever start).
    entity = _make_entity(coordinator, mock_meter)
    await _restore(entity, None)
    assert entity.native_value is None
    assert entity.available is False

    # Previous state was unavailable/unknown — must not be restored as a value.
    for bogus_state in ("unavailable", "unknown"):
        entity = _make_entity(coordinator, mock_meter)
        await _restore(entity, MagicMock(state=bogus_state, attributes={}))
        assert entity.native_value is None

    # Corrupt/non-numeric previous state must be ignored, not raise.
    entity = _make_entity(coordinator, mock_meter)
    await _restore(entity, MagicMock(state="not-a-number", attributes={}))
    assert entity.native_value is None

    # A genuinely valid previous state must be restored.
    entity = _make_entity(coordinator, mock_meter)
    await _restore(
        entity,
        MagicMock(state="42.5", attributes={"reading_date": "2024-06-01"}),
    )
    assert entity.native_value == 42.5
    assert entity.extra_state_attributes["reading_date"] == "2024-06-01"
    assert entity.available is True


# --- a display unit chosen by the user, across a reload -------------------


async def test_a_chosen_display_unit_does_not_change_the_restored_value(
    hass: HomeAssistant, mock_brunata_client, mock_meter
):
    """The state is in the display unit. Restored as m³, a reading shown in
    litres became 1000 times too high and blocked every later reading."""
    entity_id = "sensor.water_12345_consumption"
    meter = replace(
        mock_meter, unit="m³", value=151.037, reading_date=date(2026, 8, 23)
    )
    mock_brunata_client.async_get_meters = AsyncMock(return_value={"12345": meter})
    entry = MockConfigEntry(
        domain=DOMAIN, data={"email": "test@example.com", "password": "password123"}
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    er.async_get(hass).async_update_entity_options(
        entity_id, SENSOR_DOMAIN, {"unit_of_measurement": UnitOfVolume.LITERS}
    )
    await hass.async_block_till_done()
    assert float(hass.states.get(entity_id).state) == pytest.approx(151037)

    # No reading after the reload, so only the restored value can be shown.
    mock_brunata_client.async_get_meters = AsyncMock(
        return_value={"12345": replace(meter, value=None, reading_date=None)}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    state = hass.states.get(entity_id)
    assert float(state.state) == pytest.approx(151037)
    assert state.attributes["unit_of_measurement"] == UnitOfVolume.LITERS

    mock_brunata_client.async_get_meters = AsyncMock(
        return_value={
            "12345": replace(meter, value=152.0, reading_date=date(2026, 8, 24))
        }
    )
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert float(hass.states.get(entity_id).state) == pytest.approx(152000)


@pytest.mark.parametrize(
    ("state", "unit", "expected"),
    [
        # Same unit: the state is the native value, and the guard still holds.
        ("200.0", "m³", 200.0),
        # Another unit: dropped, so Brunata's reading is taken.
        ("151037.0", "L", 151.037),
        # Already multiplied by an earlier restart.
        ("151037000.0", "L", 151.037),
    ],
)
async def test_a_store_without_the_native_value_is_used_only_in_the_native_unit(
    mock_meter, state, unit, expected
):
    """Stores written by 1.6.6 and earlier hold only the meter's identity."""
    meter = replace(
        mock_meter, unit="m³", value=151.037, reading_date=date(2026, 8, 23)
    )
    coordinator = MagicMock()
    coordinator.data = {"12345": meter}
    entity = _make_entity(coordinator, meter)
    old_store = MagicMock()
    old_store.as_dict.return_value = {
        "meter_no": meter.meter_no,
        "mounting_date": meter.mounting_date.isoformat(),
    }

    await _restore(
        entity,
        State(
            "sensor.water",
            state,
            {"unit_of_measurement": unit, "reading_date": "2026-08-22"},
        ),
        old_store,
    )

    assert entity.native_value == expected


# --- the replacement baseline across a restart ----------------------------


def _replaced_pair(mock_meter):
    """The same meter_id before and after Brunata swaps the physical device."""
    old = replace(
        mock_meter,
        meter_type="Water",
        meter_type_code=2,
        unit="m3",
        meter_no="M111",
        mounting_date=datetime(2018, 10, 23, 14, 10, tzinfo=UTC),
        value=312.5,
        reading_date=date(2026, 10, 30),
    )
    new = replace(
        old,
        meter_no="M999",
        mounting_date=datetime(2026, 11, 4, 9, 0, tzinfo=UTC),
        value=0.4,
        reading_date=date(2026, 11, 10),
    )
    return old, new


async def test_replacement_while_restarted_is_still_a_replacement(mock_meter):
    """The bug this restore closes."""
    old, new = _replaced_pair(mock_meter)

    coordinator = MagicMock()
    coordinator.data = {"12345": new}
    entity = _make_entity(coordinator, new)

    await _restore(
        entity,
        MagicMock(state="312.5", attributes={"reading_date": "2026-10-30"}),
        BrunataRestoredData(
            meter_no=old.meter_no,
            mounting_date=old.mounting_date.isoformat(),
            native_value=312.5,
            native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        ),
    )

    assert entity.native_value == 0.4
    assert entity._meter_no == "M999"
    assert entity._mounting_date == new.mounting_date


async def test_restored_baseline_still_rejects_an_unexplained_decrease(mock_meter):
    """The restore must not turn the guard off. With the same meter number and
    mounting date on both sides, a fall is still a glitch."""
    old, _ = _replaced_pair(mock_meter)

    coordinator = MagicMock()
    coordinator.data = {"12345": replace(old, value=0.4, reading_date=date(2026, 11, 10))}
    entity = _make_entity(coordinator, old)

    await _restore(
        entity,
        MagicMock(state="312.5", attributes={"reading_date": "2026-10-30"}),
        BrunataRestoredData(
            meter_no=old.meter_no,
            mounting_date=old.mounting_date.isoformat(),
            native_value=312.5,
            native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        ),
    )

    assert entity.native_value == 312.5


async def test_extra_restore_state_data_round_trips(mock_meter):
    """What is written must be what from_dict() can read back, or the restore
    silently degrades to the behaviour it was added to fix."""
    _, new = _replaced_pair(mock_meter)

    coordinator = MagicMock()
    coordinator.data = {"12345": new}
    entity = _make_entity(coordinator, new)

    entity._apply_latest_reading()

    stored = entity.extra_restore_state_data.as_dict()
    restored = BrunataRestoredData.from_dict(stored)

    assert restored.meter_no == "M999"
    assert restored.mounting_date == new.mounting_date.isoformat()
    # The keys RestoreSensor.async_get_last_sensor_data() reads.
    assert stored["native_value"] == 0.4
    assert stored["native_unit_of_measurement"] == UnitOfVolume.CUBIC_METERS


@pytest.mark.parametrize("stored", [{}, {"meter_no": "M1"}, "not a dict", None])
async def test_unusable_extra_data_leaves_the_init_baseline_alone(mock_meter, stored):
    """A store written before this class existed has no such keys. That entity
    is in exactly the state it was in before, not in a broken one."""
    _, new = _replaced_pair(mock_meter)

    coordinator = MagicMock()
    coordinator.data = {"12345": new}
    entity = _make_entity(coordinator, new)

    assert BrunataRestoredData.from_dict(stored) is None

    await _restore(entity, None, None)
    assert entity._meter_no == "M999"
    assert entity._mounting_date == new.mounting_date


# --- _is_cumulative_unit() -------------------------------------------------


@pytest.mark.parametrize(
    "canonical",
    [
        UnitOfVolume.CUBIC_METERS,
        UnitOfVolume.LITERS,
        UnitOfEnergy.KILO_WATT_HOUR,
        UnitOfEnergy.GIGA_JOULE,
    ],
)
def test_a_mapped_unit_counts_up_whatever_brunata_spelled_it(canonical):
    """Once UNIT_MAP has resolved the unit, the raw spelling stops mattering:
    the same litre arrives as "liter" or "l" and must count either way."""
    assert _is_cumulative_unit(canonical, "whatever Brunata sent") is True


@pytest.mark.parametrize(
    ("raw_unit", "expected"),
    [
        # Three of Brunata's twenty allocator spellings.
        ("units", True),
        ("Doprimo units", True),
        ("VVME87 units", True),
        # Real entries in Brunata's table that Home Assistant has no constant
        # for and that carry no marker.
        ("Dal", False),
        ("Btu", False),
        ("m³ per hour", False),
        # Units no supported meter reports; any string must get an answer.
        ("°C", False),
        ("%", False),
        ("ppm", False),
        # Nothing at all. api/parse.py drops a meter whose unit did not resolve, so
        # this should not reach the function — the safe answer is still False.
        ("", False),
    ],
)
def test_an_unmapped_unit_counts_up_only_if_it_carries_the_marker(
    raw_unit, expected
):
    """With no Home Assistant constant to go on, the raw spelling is all there
    is. Anything without the marker gets the deliberately safe answer."""
    assert _is_cumulative_unit(None, raw_unit) is expected


@pytest.mark.parametrize(
    ("raw_unit", "expected"),
    [
        # Recognised consumption units, spelled as Brunata's table spells them.
        ("m3", SensorStateClass.TOTAL),
        ("m³", SensorStateClass.TOTAL),
        ("liter", SensorStateClass.TOTAL),
        ("kWh", SensorStateClass.TOTAL),
        ("GJ", SensorStateClass.TOTAL),
        # Allocator units, including the vendor-specific spellings.
        ("units", SensorStateClass.TOTAL),
        ("Doprimo units", SensorStateClass.TOTAL),
        ("Zenner units", SensorStateClass.TOTAL),
        # Real table entries a supported meter could plausibly carry that Home
        # Assistant has no constant for: a volume, an energy and a flow rate.
        ("Dal", SensorStateClass.MEASUREMENT),
        ("Btu", SensorStateClass.MEASUREMENT),
        ("m³ per hour", SensorStateClass.MEASUREMENT),
    ],
)
async def test_state_class_follows_whether_the_unit_accumulates(
    mock_meter, raw_unit, expected
):
    """That the entity wires itself to _is_cumulative_unit(), on units a water
    meter could actually arrive with.
    """
    entity = _make_entity(MagicMock(), replace(mock_meter, unit=raw_unit))

    assert entity.state_class == expected


@pytest.mark.parametrize(
    "raw_unit", ["m3", "kWh", "units", "Dal", "Btu", "m³ per hour"]
)
async def test_every_meter_keeps_a_state_class(mock_meter, raw_unit):
    """Both classes are recorded in Long Term Statistics — MEASUREMENT stores
    min/max/mean where TOTAL stores a sum. Dropping the state class
    instead would be the one outcome that costs a meter its history."""
    entity = _make_entity(MagicMock(), replace(mock_meter, unit=raw_unit))

    assert entity.state_class is not None


async def test_an_unrecognised_measuring_unit_is_allowed_to_fall(mock_meter):
    """The fallback behaviour for a unit outside water, energy and allocators."""
    meter = replace(mock_meter, unit="Dal")

    coordinator = MagicMock()
    coordinator.data = {"12345": meter}
    entity = _make_entity(coordinator, meter)

    for value, day in ((1510.4, 1), (1512.0, 2), (1499.8, 3), (1503.1, 4)):
        coordinator.data = {
            "12345": replace(meter, value=value, reading_date=date(2026, 6, day))
        }
        entity._apply_latest_reading()
        assert entity.native_value == value


async def test_a_counting_meter_is_still_guarded(mock_meter):
    """The other half of the same rule: relaxing the guard for measurements
    must not relax it for consumption."""
    meter = replace(mock_meter, meter_type="Water", meter_type_code=2, unit="m3")

    coordinator = MagicMock()
    coordinator.data = {"12345": meter}
    entity = _make_entity(coordinator, meter)

    coordinator.data = {
        "12345": replace(meter, value=312.5, reading_date=date(2026, 6, 1))
    }
    entity._apply_latest_reading()

    coordinator.data = {
        "12345": replace(meter, value=1.0, reading_date=date(2026, 6, 2))
    }
    entity._apply_latest_reading()

    assert entity.native_value == 312.5


# --- log noise ------------------------------------------------------------


async def test_rejected_decrease_is_logged_once_per_run(mock_meter, caplog):
    """The cached value is never lowered, so a decrease rejected once is
    rejected again every poll — 24 identical lines a day, potentially forever.
    The first one carries everything the rest do."""
    meter = replace(mock_meter, meter_type="Water", meter_type_code=2, unit="m3")

    coordinator = MagicMock()
    coordinator.data = {"12345": meter}
    entity = _make_entity(coordinator, meter)
    entity._apply_latest_reading()

    coordinator.data = {
        "12345": replace(meter, value=312.5, reading_date=date(2026, 6, 1))
    }
    entity._apply_latest_reading()

    with caplog.at_level(logging.WARNING):
        caplog.clear()
        for day in (2, 3, 4):
            coordinator.data = {
                "12345": replace(meter, value=1.0, reading_date=date(2026, 6, day))
            }
            entity._apply_latest_reading()

        assert caplog.text.count("reported a decrease") == 1

        # An accepted reading makes the next rejection news again.
        coordinator.data = {
            "12345": replace(meter, value=313.0, reading_date=date(2026, 6, 5))
        }
        entity._apply_latest_reading()
        coordinator.data = {
            "12345": replace(meter, value=1.0, reading_date=date(2026, 6, 6))
        }
        entity._apply_latest_reading()

    assert caplog.text.count("reported a decrease") == 2


# --- reset dates other than 1 January -------------------------------------
#
# Issue #88: allocators zeroed on 1 June. Readings from the issue: 761 on
# 31 May, 0 on 1 June.


@pytest.mark.parametrize(
    ("days", "new_value", "expected"),
    [
        # The maintainer's 1 January 2026 reset, read off the live endpoint:
        # a meter with no consumption either side, and one with some.
        ([0.0, 0.0], 0.0, True),
        ([6.0, 7.0], 5.0, True),
        # More on the meter than was used since the period began.
        ([6.0, 7.0], 20.0, False),
        # A fall Brunata did not treat as a reset shows as a negative day.
        ([3.0, -758.0], 0.0, False),
        # Days Brunata could not compute are left out of the sum.
        ([None, 4.0], 4.0, True),
        # Brunata may round its figures, so one unit more is allowed.
        ([None, 4.0], 5.0, True),
        ([0.0, 0.0], 0.4, True),
        # The null day could make up the difference, so not decided.
        ([None, 4.0], 5.1, None),
        # The day of the fall has no figure yet.
        ([6.0, None], 0.0, None),
        # A negative day decides it, whatever the null day turns out to be.
        ([None, -758.0], 0.0, False),
        # No figures is no answer.
        ([None, None], 0.0, None),
        ([], 0.0, None),
        (None, 0.0, None),
    ],
)
def test_consumption_shows_reset(days, new_value, expected):
    assert _consumption_shows_reset(days, new_value) is expected


def _june_allocator(mock_meter, hass, days):
    """An allocator at 761 on 31 May, attached to hass, with Brunata answering
    `days` (or raising it) when asked about its consumption."""
    meter = replace(
        mock_meter,
        meter_type="Radiator",
        meter_type_code=1,
        unit="units",
        allocation_unit="O",
    )
    coordinator = MagicMock()
    coordinator.is_rate_limited = False
    coordinator.is_login_paused = False
    coordinator.data = {
        "12345": replace(meter, value=761.0, reading_date=date(2026, 5, 31))
    }
    if isinstance(days, Exception):
        coordinator.client.async_get_daily_consumption = AsyncMock(side_effect=days)
    else:
        coordinator.client.async_get_daily_consumption = AsyncMock(return_value=days)

    entity = _make_entity(coordinator, meter)
    entity.hass = hass
    entity.async_write_ha_state = MagicMock()
    entity._apply_latest_reading()
    assert entity.native_value == 761.0
    return entity, coordinator, meter


async def test_a_reset_on_another_date_is_accepted_when_brunata_confirms_it(
    hass: HomeAssistant, mock_meter
):
    entity, coordinator, meter = _june_allocator(mock_meter, hass, [0.0, 0.0])

    coordinator.data = {
        "12345": replace(meter, value=0.0, reading_date=date(2026, 6, 1))
    }
    entity._apply_latest_reading()
    # Held back while Brunata is asked.
    assert entity.native_value == 761.0

    await hass.async_block_till_done(wait_background_tasks=True)

    assert entity.native_value == 0.0
    assert entity.extra_state_attributes["reading_date"] == "2026-06-01"
    entity.async_write_ha_state.assert_called_once()
    # Whole local days, from the day of the last accepted reading to the end
    # of the day of the fall.
    coordinator.client.async_get_daily_consumption.assert_awaited_once_with(
        "12345",
        "O",
        dt_util.start_of_local_day(date(2026, 5, 31)),
        dt_util.start_of_local_day(date(2026, 6, 2)),
    )


async def test_a_fall_brunata_does_not_confirm_is_rejected_and_asked_once(
    hass: HomeAssistant, mock_meter, caplog
):
    entity, coordinator, meter = _june_allocator(
        mock_meter, hass, [3.0, -758.0]
    )

    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            coordinator.data = {
                "12345": replace(meter, value=6.0, reading_date=date(2026, 6, 1))
            }
            entity._apply_latest_reading()
            await hass.async_block_till_done(wait_background_tasks=True)

    assert entity.native_value == 761.0
    assert caplog.text.count("reported a decrease") == 1
    # The same fall from the same baseline is not asked about every poll.
    assert coordinator.client.async_get_daily_consumption.await_count == 1


async def test_a_failed_question_is_asked_again_at_the_next_poll(
    hass: HomeAssistant, mock_meter, caplog, freezer
):
    freezer.move_to("2026-06-02 10:00:00+00:00")
    entity, coordinator, meter = _june_allocator(
        mock_meter, hass, BrunataConnectionError("down")
    )

    with caplog.at_level(logging.WARNING):
        for day in (1, 2, 2):
            coordinator.data = {
                "12345": replace(meter, value=0.0, reading_date=date(2026, 6, day))
            }
            entity._apply_latest_reading()
            await hass.async_block_till_done(wait_background_tasks=True)

    assert entity.native_value == 761.0
    # Not an answer, so not a warning either.
    assert "reported a decrease" not in caplog.text
    assert coordinator.client.async_get_daily_consumption.await_count == 2


async def test_a_fall_without_figures_yet_is_asked_about_again(
    hass: HomeAssistant, mock_meter, caplog, freezer
):
    """Null means Brunata has not computed the day, not that it said no."""
    freezer.move_to("2026-06-02 10:00:00+00:00")
    entity, coordinator, meter = _june_allocator(mock_meter, hass, [None, None])
    coordinator.data = {
        "12345": replace(meter, value=0.0, reading_date=date(2026, 6, 1))
    }

    entity._apply_latest_reading()
    coordinator.data = {
        "12345": replace(meter, value=0.0, reading_date=date(2026, 6, 2))
    }

    with caplog.at_level(logging.WARNING):
        entity._apply_latest_reading()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert entity.native_value == 761.0
        assert "reported a decrease" not in caplog.text

        # The same reading, once Brunata has the figures.
        coordinator.client.async_get_daily_consumption.return_value = [0.0, 0.0]
        entity._apply_latest_reading()
        await hass.async_block_till_done(wait_background_tasks=True)

    assert entity.native_value == 0.0
    assert "reported a decrease" not in caplog.text


async def test_a_fall_left_without_figures_is_warned_about_once(
    hass: HomeAssistant, mock_meter, caplog, freezer
):
    """The user must hear about a sensor that stands still, but it keeps asking."""
    freezer.move_to("2026-06-03 10:00:00+00:00")
    entity, coordinator, meter = _june_allocator(mock_meter, hass, None)
    coordinator.data = {
        "12345": replace(meter, value=0.0, reading_date=date(2026, 6, 1))
    }

    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            entity._apply_latest_reading()
            await hass.async_block_till_done(wait_background_tasks=True)

    assert caplog.text.count("reported a decrease") == 1
    assert coordinator.client.async_get_daily_consumption.await_count == 3


async def test_a_rate_limited_question_starts_the_pause(
    hass: HomeAssistant, mock_meter
):
    entity, coordinator, meter = _june_allocator(
        mock_meter, hass, BrunataApiError("rate limit", 429, 7200)
    )
    coordinator.data = {
        "12345": replace(meter, value=0.0, reading_date=date(2026, 6, 1))
    }
    entity._apply_latest_reading()
    await hass.async_block_till_done(wait_background_tasks=True)

    coordinator.async_start_rate_limit_pause.assert_called_once_with(7200)


@pytest.mark.parametrize("pause", ["is_rate_limited", "is_login_paused"])
async def test_no_question_is_asked_during_a_pause(
    hass: HomeAssistant, mock_meter, caplog, pause
):
    entity, coordinator, meter = _june_allocator(mock_meter, hass, [0.0, 0.0])
    setattr(coordinator, pause, True)
    coordinator.data = {
        "12345": replace(meter, value=0.0, reading_date=date(2026, 6, 1))
    }
    with caplog.at_level(logging.WARNING):
        entity._apply_latest_reading()
        await hass.async_block_till_done(wait_background_tasks=True)

    assert coordinator.client.async_get_daily_consumption.await_count == 0
    assert "reported a decrease" not in caplog.text


async def test_a_confirmed_reset_also_covers_later_readings(
    hass: HomeAssistant, mock_meter
):
    """A newer reading may be in the coordinator by the time the answer
    arrives. It is past the same reset, so the same answer covers it."""
    entity, coordinator, meter = _june_allocator(mock_meter, hass, [0.0, 0.0])

    coordinator.data = {
        "12345": replace(meter, value=0.0, reading_date=date(2026, 6, 1))
    }
    entity._apply_latest_reading()
    coordinator.data = {
        "12345": replace(meter, value=1.0, reading_date=date(2026, 6, 2))
    }

    await hass.async_block_till_done(wait_background_tasks=True)

    assert entity.native_value == 1.0


def _reset_allocator(mock_meter, hass, baseline_day, days, value=761.0):
    """An allocator with an accepted reading on baseline_day, and a function
    that polls a new reading at a given UTC time."""
    entity, coordinator, meter = _june_allocator(mock_meter, hass, days)
    entity._attr_native_value = value
    entity._last_reading_day = baseline_day

    async def _poll(freezer, now, new_value, day, read_at=None):
        freezer.move_to(now)
        coordinator.data = {
            "12345": replace(
                meter, value=new_value, reading_date=day, reading_time=read_at
            )
        }
        entity._apply_latest_reading()
        await hass.async_block_till_done(wait_background_tasks=True)
        return entity.native_value

    return entity, coordinator.client.async_get_daily_consumption, _poll


@pytest.mark.parametrize(
    "reset_day",
    [
        date(2026, 1, 1),
        date(2026, 3, 25),
        # The days the clocks change in Denmark.
        date(2026, 3, 29),
        date(2026, 10, 25),
        date(2026, 6, 1),
        date(2026, 9, 14),
        date(2027, 1, 1),
        date(2028, 2, 29),
    ],
)
async def test_a_reset_is_accepted_on_any_date_once_the_day_is_over(
    hass: HomeAssistant, mock_meter, caplog, freezer, reset_day
):
    """New readings keep coming, and Brunata has the day's figure only late in
    the morning. The same rule applies on every date."""
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    before = reset_day - timedelta(days=1)
    after = reset_day + timedelta(days=1)
    _, lookup, poll = _reset_allocator(mock_meter, hass, before, [6.0, None])

    with caplog.at_level(logging.WARNING):
        # Held back on the day itself, without asking.
        assert await poll(freezer, f"{reset_day} 10:00:00+00:00", 2.0, reset_day) == 761.0
        assert await poll(freezer, f"{reset_day} 20:00:00+00:00", 5.0, reset_day) == 761.0
        lookup.assert_not_awaited()

        # The day is over, but has no figure yet.
        assert await poll(freezer, f"{after} 04:00:00+00:00", 6.0, after) == 761.0
        lookup.return_value = [6.0, 5.5]
        # The answer about the first fall also covers the newest reading.
        assert await poll(freezer, f"{after} 10:00:00+00:00", 20.0, after) == 20.0

    lookup.assert_awaited_with(
        "12345", "O", dt_util.start_of_local_day(before), dt_util.start_of_local_day(after)
    )
    assert "reported a decrease" not in caplog.text


@pytest.mark.parametrize(
    "reset_day", [date(2026, 1, 1), date(2026, 3, 25), date(2026, 6, 1)]
)
@pytest.mark.parametrize("today", [0.0, 1.0])
async def test_a_reset_is_accepted_the_same_day_after_a_second_low_reading(
    hass: HomeAssistant, mock_meter, freezer, reset_day, today
):
    """The readings Brunata had for a real reset: 775 at 23:58, 0 at 02:00 and
    1 at 03:58. Brunata keeps a whole-number figure for the current day."""
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    before = reset_day - timedelta(days=1)
    _, lookup, poll = _reset_allocator(
        mock_meter, hass, before, [6.0, today], value=775.0
    )
    midnight = dt_util.start_of_local_day(reset_day)

    first = midnight + timedelta(hours=2)
    for hours in (2, 3):
        # The same reading twice is still only one reading.
        now = midnight + timedelta(hours=hours, minutes=59)
        assert await poll(freezer, now, 0.0, reset_day, first) == 775.0
    lookup.assert_not_awaited()

    second = midnight + timedelta(hours=3, minutes=58)
    now = midnight + timedelta(hours=4, minutes=59)
    assert await poll(freezer, now, 1.0, reset_day, second) == 1.0
    assert lookup.await_count == 1


@pytest.mark.parametrize("today", [None, -775.0, 0.0])
async def test_an_unfinished_day_is_not_a_final_no(
    hass: HomeAssistant, mock_meter, caplog, freezer, today
):
    """Brunata may have no figure, or not yet the right one, for today."""
    day, after = date(2026, 3, 25), date(2026, 3, 26)
    _, lookup, poll = _reset_allocator(
        mock_meter, hass, date(2026, 3, 24), [0.0, today]
    )
    with caplog.at_level(logging.WARNING):
        for hour in (10, 12, 14):
            now = datetime(2026, 3, 25, hour, tzinfo=UTC)
            assert await poll(freezer, now, 5.0 + hour, day, now) == 761.0
        assert lookup.await_count == 2

        lookup.return_value = [0.0, 20.0]
        now = datetime(2026, 3, 26, 12, tzinfo=UTC)
        assert await poll(freezer, now, 24.0, after, now) == 24.0
    assert "reported a decrease" not in caplog.text


async def test_an_old_value_dated_on_the_day_of_the_reset_does_not_block_it(
    hass: HomeAssistant, mock_meter, freezer
):
    """A reading from 1 January before the reset at 02:00."""
    day = date(2027, 1, 1)
    _, lookup, poll = _reset_allocator(mock_meter, hass, date(2026, 12, 31), [6.0])
    assert await poll(freezer, "2027-01-01 01:30:00+00:00", 761.4, day) == 761.4
    assert await poll(freezer, "2027-01-01 10:00:00+00:00", 2.0, day) == 761.4
    assert await poll(freezer, "2027-01-02 10:00:00+00:00", 9.0, date(2027, 1, 2)) == 9.0
    assert lookup.await_count == 1


async def test_a_restart_while_waiting_only_delays_the_reset(
    hass: HomeAssistant, mock_meter, freezer
):
    """The first fall is not stored, so the newest reading takes its place."""
    entity, _, poll = _reset_allocator(
        mock_meter, hass, date(2026, 3, 24), [6.0, 6.0, 6.0]
    )
    await poll(freezer, "2026-03-25 10:00:00+00:00", 2.0, date(2026, 3, 25))
    entity._pending_fall = None
    day = date(2026, 3, 26)
    assert await poll(freezer, "2026-03-26 10:00:00+00:00", 9.0, day) == 761.0
    day = date(2026, 3, 27)
    assert await poll(freezer, "2026-03-27 10:00:00+00:00", 14.0, day) == 14.0


async def test_a_brief_fall_at_new_year_is_not_taken_as_a_reset(
    hass: HomeAssistant, mock_meter, freezer
):
    day = date(2027, 1, 1)
    _, lookup, poll = _reset_allocator(mock_meter, hass, date(2026, 12, 31), [6.0, 6.0])
    assert await poll(freezer, "2027-01-01 10:00:00+00:00", 0.0, day) == 761.0
    assert await poll(freezer, "2027-01-01 11:00:00+00:00", 760.9, day) == 761.0
    assert await poll(freezer, "2027-01-01 12:00:00+00:00", 761.5, day) == 761.5
    lookup.assert_not_awaited()


async def test_a_misreading_on_a_meter_read_once_a_day_is_not_a_reset(
    hass: HomeAssistant, mock_meter, freezer
):
    """The day is over before the next reading corrects it. Brunata may leave
    the misreading out of its figures, so they do not reveal it."""
    _, lookup, poll = _reset_allocator(
        mock_meter, hass, date(2026, 3, 24), [0.0, 0.0]
    )
    low = date(2026, 3, 25)
    assert await poll(freezer, "2026-03-25 01:59:00+00:00", 0.0, low) == 761.0
    assert await poll(freezer, "2026-03-26 00:30:00+00:00", 0.0, low) == 761.0
    day = date(2026, 3, 26)
    assert await poll(freezer, "2026-03-26 01:59:00+00:00", 761.0, day) == 761.0
    lookup.assert_not_awaited()


async def test_a_reset_without_a_second_reading_is_decided_after_two_days(
    hass: HomeAssistant, mock_meter, freezer
):
    _, _, poll = _reset_allocator(mock_meter, hass, date(2026, 3, 24), [0.0, 0.0])
    day = date(2026, 3, 25)
    assert await poll(freezer, "2026-03-25 10:00:00+00:00", 0.0, day) == 761.0
    assert await poll(freezer, "2026-03-26 10:00:00+00:00", 0.0, day) == 761.0
    assert await poll(freezer, "2026-03-27 10:00:00+00:00", 0.0, day) == 0.0


async def test_a_fall_brunata_declines_at_new_year_is_rejected(
    hass: HomeAssistant, mock_meter, caplog, freezer
):
    day, after = date(2027, 1, 1), date(2027, 1, 2)
    _, _, poll = _reset_allocator(mock_meter, hass, date(2026, 12, 31), [6.0, -761.0])
    await poll(freezer, "2027-01-01 10:00:00+00:00", 0.0, day)
    assert await poll(freezer, "2027-01-02 10:00:00+00:00", 0.0, after) == 761.0
    assert caplog.text.count("reported a decrease") == 1


@pytest.mark.parametrize(
    "answer", [None, [6.0], [6.0, None], BrunataConnectionError("down")]
)
@pytest.mark.parametrize(
    ("baseline_day", "accepted"),
    [(date(2026, 12, 31), True), (date(2026, 3, 24), False)],
)
async def test_without_an_answer_the_turn_of_the_year_decides_after_two_days(
    hass: HomeAssistant, mock_meter, caplog, freezer, answer, baseline_day, accepted
):
    """On any other date the user is warned instead. Readings keep coming, so
    the two days count from the first fall."""
    entity, lookup, poll = _reset_allocator(mock_meter, hass, baseline_day, answer)
    if isinstance(answer, Exception):
        lookup.side_effect = answer
    first, second, third = (baseline_day + timedelta(days=n) for n in (1, 2, 3))

    await poll(freezer, f"{first} 10:00:00+00:00", 1.0, first)
    assert await poll(freezer, f"{second} 10:00:00+00:00", 5.0, second) == 761.0
    assert "reported a decrease" not in caplog.text

    result = await poll(freezer, f"{third} 10:00:00+00:00", 9.0, third)
    assert result == (9.0 if accepted else 761.0)
    assert caplog.text.count("reported a decrease") == (0 if accepted else 1)


async def test_an_older_reading_does_not_replace_a_newer_one(
    hass: HomeAssistant, mock_meter, freezer
):
    """Last year's value coming back would count the whole year again."""
    _, _, poll = _reset_allocator(
        mock_meter, hass, date(2027, 1, 2), [0.0, 0.0], value=5.0
    )
    now = "2027-01-02 12:00:00+00:00"
    assert await poll(freezer, now, 761.0, date(2026, 12, 31)) == 5.0
    assert await poll(freezer, now, 5.4, date(2027, 1, 2)) == 5.4


async def test_a_last_date_in_the_future_does_not_block_new_readings(
    hass: HomeAssistant, mock_meter, freezer
):
    _, _, poll = _reset_allocator(
        mock_meter, hass, date(2099, 1, 1), [0.0, 0.0], value=5.0
    )
    assert (
        await poll(freezer, "2027-01-02 12:00:00+00:00", 6.0, date(2027, 1, 2)) == 6.0
    )


async def test_an_allocator_without_an_allocation_unit_is_not_asked_about(
    hass: HomeAssistant, mock_meter, caplog
):
    """Without allocationUnit the request cannot be made, so the fall is
    rejected with the warning straight away, as before."""
    entity, coordinator, meter = _june_allocator(mock_meter, hass, [0.0, 0.0])
    meter = replace(meter, allocation_unit=None)

    with caplog.at_level(logging.WARNING):
        coordinator.data = {
            "12345": replace(meter, value=0.0, reading_date=date(2026, 6, 1))
        }
        entity._apply_latest_reading()
        await hass.async_block_till_done(wait_background_tasks=True)

    assert entity.native_value == 761.0
    assert caplog.text.count("reported a decrease") == 1
    coordinator.client.async_get_daily_consumption.assert_not_awaited()


async def test_a_water_meter_that_falls_is_not_asked_about(
    hass: HomeAssistant, mock_meter
):
    """Only heat cost allocators are reset once a year. A water meter that
    falls without being replaced is a glitch, as before."""
    meter = replace(mock_meter, allocation_unit="K")
    coordinator = MagicMock()
    coordinator.data = {
        "12345": replace(meter, value=312.5, reading_date=date(2026, 5, 31))
    }
    coordinator.client.async_get_daily_consumption = AsyncMock(return_value=[0.0])
    entity = _make_entity(coordinator, meter)
    entity.hass = hass
    entity._apply_latest_reading()

    coordinator.data = {
        "12345": replace(meter, value=0.0, reading_date=date(2026, 6, 1))
    }
    entity._apply_latest_reading()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert entity.native_value == 312.5
    coordinator.client.async_get_daily_consumption.assert_not_awaited()


# --- placement (the customer's label in Brunata Online) -------------------

async def test_sensor_device_name_uses_placement_when_present(mock_meter):
    """When a placement is available, the device name leads with it, so the
    device is recognisable without opening it."""
    meter = replace(mock_meter, placement="Bathroom (Cold)")
    coordinator = MagicMock()
    coordinator.data = {"12345": meter}
    entity = _make_entity(coordinator, meter)

    assert entity._attr_device_info["name"] == "Water - Bathroom (Cold)"


async def test_sensor_device_name_falls_back_without_placement(mock_meter):
    """No placement set in Brunata keeps the original
    type+ID name rather than showing something blank."""
    coordinator = MagicMock()
    coordinator.data = {"12345": mock_meter}
    entity = _make_entity(coordinator, mock_meter)

    assert entity._attr_device_info["name"] == "Water (12345)"


async def test_sensor_device_carries_the_serial_and_a_link_to_the_portal(mock_meter):
    """The device page shows the meter number and links to Brunata Online."""
    coordinator = MagicMock()
    coordinator.data = {"12345": mock_meter}
    entity = _make_entity(coordinator, mock_meter)

    assert entity._attr_device_info["serial_number"] == mock_meter.meter_no
    assert entity._attr_device_info["configuration_url"] == BASE_URL


async def test_sensor_extra_state_attributes_include_placement_when_set(mock_meter):
    meter = replace(mock_meter, placement="Living room")
    coordinator = MagicMock()
    coordinator.data = {"12345": meter}
    entity = _make_entity(coordinator, meter)

    assert entity.extra_state_attributes["placement"] == "Living room"


async def test_sensor_extra_state_attributes_omit_placement_when_absent(mock_meter):
    coordinator = MagicMock()
    coordinator.data = {"12345": mock_meter}
    entity = _make_entity(coordinator, mock_meter)

    assert "placement" not in entity.extra_state_attributes


async def test_sensor_placement_follows_later_updates(mock_meter):
    """Relabelling a meter in Brunata's UI has to reach the attribute."""
    meter = replace(mock_meter, placement="Living room")
    coordinator = MagicMock()
    coordinator.data = {"12345": meter}
    entity = _make_entity(coordinator, meter)
    assert entity.extra_state_attributes["placement"] == "Living room"

    coordinator.data = {"12345": replace(meter, value=200.0, placement="Kitchen")}
    entity._apply_latest_reading()

    assert entity.extra_state_attributes["placement"] == "Kitchen"


async def test_sensor_placement_updates_even_when_the_reading_is_rejected(mock_meter):
    """A held-back reading must not hold back the label."""
    meter = replace(mock_meter, value=100.0, placement="Living room")
    coordinator = MagicMock()
    coordinator.data = {"12345": meter}
    entity = _make_entity(coordinator, meter)
    entity._apply_latest_reading()
    assert entity.native_value == 100.0

    # An unconfirmed mid-year decrease: the value is rejected, the label is not.
    coordinator.data = {
        "12345": replace(
            meter, value=1.0, reading_date=date(2024, 6, 15), placement="Kitchen"
        )
    }
    entity._apply_latest_reading()

    assert entity.native_value == 100.0
    assert entity.extra_state_attributes["placement"] == "Kitchen"


async def test_the_log_follows_a_relabelled_meter(mock_meter, caplog):
    meter = replace(mock_meter, value=100.0, placement="Living room")
    coordinator = MagicMock()
    coordinator.data = {"12345": meter}
    entity = _make_entity(coordinator, meter)
    entity._apply_latest_reading()

    fall = replace(
        meter,
        value=1.0,
        reading_date=date(2024, 6, 15),
        placement="Kitchen",
        name_is_shared=True,
    )
    coordinator.data = {"12345": fall}
    entity._apply_latest_reading()

    assert "Water - Kitchen (12345) reported a decrease" in caplog.text


async def test_device_name_follows_a_relabelled_meter(
    hass: HomeAssistant, mock_brunata_client, mock_meter, device_for_meter
):
    """DeviceInfo is only read when the entity is added, so a meter renamed in
    Brunata's own UI used to keep its old device name until the config entry
    was reloaded — while the placement attribute updated on the next poll. The
    attribute saying "Kitchen" next to a device called "Water - Living room" is
    what a user notices."""
    meter = replace(mock_meter, placement="Living room")
    mock_brunata_client.async_get_meters = AsyncMock(return_value={"12345": meter})

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": "test@example.com", "password": "password123"},
    )
    entry.add_to_hass(hass)

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert device_for_meter(hass, entry, "12345").name == "Water - Living room"

    mock_brunata_client.async_get_meters = AsyncMock(
        return_value={"12345": replace(meter, placement="Kitchen", value=200.0)}
    )
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    device = device_for_meter(hass, entry, "12345")
    assert device.name == "Water - Kitchen"
    # A relabelling must not disturb the meter type shown on the device page.
    assert device.model == "Water"


async def test_device_model_follows_a_meter_type_that_resolves_later(
    hass: HomeAssistant, mock_brunata_client, mock_meter, device_for_meter
):
    """A meter type that could not be resolved has to stop showing a raw code."""
    meter = replace(mock_meter, meter_type="2", placement="Living room")
    mock_brunata_client.async_get_meters = AsyncMock(return_value={"12345": meter})

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": "test@example.com", "password": "password123"},
    )
    entry.add_to_hass(hass)

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    device = device_for_meter(hass, entry, "12345")
    assert device.name == "2 - Living room"
    assert device.model == "2"

    mock_brunata_client.async_get_meters = AsyncMock(
        return_value={"12345": replace(meter, meter_type="Water", value=200.0)}
    )
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    device = device_for_meter(hass, entry, "12345")
    assert device.name == "Water - Living room"
    assert device.model == "Water"


async def test_sensor_placement_is_cleared_when_it_disappears(mock_meter):
    """A label removed in Brunata's UI comes back as null in the payload. The
    attribute should follow rather than serve one the API no longer reports."""
    meter = replace(mock_meter, placement="Living room")
    coordinator = MagicMock()
    coordinator.data = {"12345": meter}
    entity = _make_entity(coordinator, meter)

    coordinator.data = {"12345": replace(meter, value=200.0, placement=None)}
    entity._apply_latest_reading()

    assert "placement" not in entity.extra_state_attributes


# --- availability ----------------------------------------------------------


async def test_a_meter_that_disappears_from_the_payload_goes_unavailable(mock_meter):
    """Brunata drops a dismounted meter, and _parse_meters() drops it again on
    dismountedDate, so it simply stops appearing in the coordinator's data.
    """
    coordinator = MagicMock()
    coordinator.data = {"12345": mock_meter}
    coordinator.last_update_success = True

    entity = _make_entity(coordinator, mock_meter)
    entity._apply_latest_reading()
    assert entity.available is True

    coordinator.data = {}
    assert entity.available is False


async def test_a_meter_skipped_for_an_unusable_unit_stays_available(mock_meter):
    """Missing from the payload is not the same as gone."""
    coordinator = MagicMock()
    coordinator.data = {"12345": mock_meter}
    coordinator.last_update_success = True
    coordinator.last_parse = ParseReport(frozenset(), 1)

    entity = _make_entity(coordinator, mock_meter)
    entity._apply_latest_reading()
    assert entity.available is True

    # The unit stopped resolving: the meter is gone from the payload, but
    # api/parse.py says it is only skipped.
    coordinator.data = {}
    coordinator.last_parse = ParseReport(frozenset({"12345"}), 1)

    assert entity.available is True
    assert entity.native_value == mock_meter.value


async def test_a_dismounted_meter_still_goes_unavailable(mock_meter):
    """The other half. Relaxing the rule for a skipped meter must not relax it
    for one Brunata has actually taken off the wall — that device showing a
    final reading forever is indistinguishable from a working one."""
    coordinator = MagicMock()
    coordinator.data = {"12345": mock_meter}
    coordinator.last_update_success = True
    coordinator.last_parse = ParseReport(frozenset(), 1)

    entity = _make_entity(coordinator, mock_meter)
    entity._apply_latest_reading()
    assert entity.available is True

    # Gone from the payload, and not among the skipped ids.
    coordinator.data = {}
    coordinator.last_parse = ParseReport(frozenset(), 1)

    assert entity.available is False


async def test_a_failed_update_does_not_make_the_sensor_unavailable(mock_meter):
    """This override exists to *ignore* coordinator.last_update_success, and
    that is the decision the test is here to hold.
    """
    coordinator = MagicMock()
    coordinator.data = {"12345": mock_meter}
    coordinator.last_update_success = True

    entity = _make_entity(coordinator, mock_meter)
    entity._apply_latest_reading()
    assert entity.available is True

    # The coordinator keeps the previous data on failure, which is exactly the
    # state being modelled here.
    coordinator.last_update_success = False
    assert entity.available is True


async def test_a_meter_that_has_never_reported_is_unavailable(mock_meter):
    """The entity is created for a meter with no reading — so it picks one up
    when Brunata eventually sends it — but it must not present as a working
    sensor with an empty state in the meantime."""
    meter = replace(mock_meter, value=None, reading_date=None)
    coordinator = MagicMock()
    coordinator.data = {"12345": meter}
    coordinator.last_update_success = True

    entity = _make_entity(coordinator, meter)
    entity._apply_latest_reading()

    assert entity.native_value is None
    assert entity.available is False


async def test_availability_survives_a_coordinator_with_no_data_yet(mock_meter):
    """coordinator.data is None before the first refresh completes. A restored
    value must not be reported as unavailable just because the first poll has
    not landed."""
    coordinator = MagicMock()
    coordinator.data = None
    coordinator.last_update_success = True

    entity = _make_entity(coordinator, mock_meter)
    entity._attr_native_value = 151.037

    assert entity.available is True


async def test_transmitting_is_cleared_when_the_meter_disappears(mock_meter):
    """`transmitting` is a claim about the meter right now."""
    coordinator = MagicMock()
    coordinator.data = {"12345": mock_meter}
    coordinator.last_update_success = True

    entity = _make_entity(coordinator, mock_meter)
    entity._apply_latest_reading()
    assert entity.extra_state_attributes["transmitting"] is True

    coordinator.data = {}
    entity._apply_latest_reading()

    # An unknown value has no key at all.
    assert "transmitting" not in entity.extra_state_attributes
    assert entity.native_value == mock_meter.value
    assert entity.available is False


# --- total of the heat cost allocators -------------------------------------


def _allocator(mock_meter, meter_id, value, reading_date=date(2024, 1, 1)):
    return replace(
        mock_meter,
        meter_id=meter_id,
        meter_no=f"M{meter_id}",
        meter_type="Radiator",
        meter_type_code=1,
        unit="units",
        value=value,
        reading_date=reading_date,
        decimals=0,
    )


async def _setup_meters(hass, mock_brunata_client, meters):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": "test@example.com", "password": "password123"},
    )
    entry.add_to_hass(hass)
    mock_brunata_client.async_get_meters = AsyncMock(return_value=dict(meters))
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    total_id = er.async_get(hass).async_get_entity_id(
        SENSOR_DOMAIN, DOMAIN, f"brunata_{entry.entry_id}_allocator_total"
    )
    return entry, total_id


async def test_the_allocator_total_starts_at_zero_and_counts_only_allocators(
    hass: HomeAssistant, mock_brunata_client, mock_meter
):
    meters = {
        "1": _allocator(mock_meter, "1", 100.5),
        "2": _allocator(mock_meter, "2", 50.0),
        "12345": mock_meter,
    }
    entry, total_id = await _setup_meters(hass, mock_brunata_client, meters)

    assert total_id is not None
    state = hass.states.get(total_id)
    assert float(state.state) == 0.0
    assert state.attributes["unit_of_measurement"] == "units"
    assert state.attributes["state_class"] == SensorStateClass.TOTAL
    assert state.attributes["friendly_name"] == (
        "Heat cost allocators Total consumption"
    )

    # The water meter's increase is not counted.
    meters["1"] = _allocator(mock_meter, "1", 101.0)
    meters["12345"] = replace(mock_meter, value=200.0)
    mock_brunata_client.async_get_meters = AsyncMock(return_value=dict(meters))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert float(hass.states.get(total_id).state) == 0.5


async def test_there_is_no_total_without_heat_cost_allocators(
    hass: HomeAssistant, mock_brunata_client, mock_meter
):
    _, total_id = await _setup_meters(
        hass, mock_brunata_client, {"12345": mock_meter}
    )
    assert total_id is None


async def test_the_allocator_total_counts_increases_and_never_falls(
    hass: HomeAssistant, mock_brunata_client, mock_meter
):
    """An annual reset adds the new value instead of lowering the total."""
    entry, total_id = await _setup_meters(
        hass,
        mock_brunata_client,
        {
            "1": _allocator(mock_meter, "1", 100.5),
            "2": _allocator(mock_meter, "2", 50.0),
        },
    )
    coordinator = entry.runtime_data

    mock_brunata_client.async_get_meters = AsyncMock(
        return_value={
            "1": _allocator(mock_meter, "1", 102.5),
            "2": _allocator(mock_meter, "2", 50.0),
        }
    )
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert float(hass.states.get(total_id).state) == 2.0

    # Meter 1 has reset in the new year; meter 2 has not reported yet.
    mock_brunata_client.async_get_meters = AsyncMock(
        return_value={
            "1": _allocator(mock_meter, "1", 1.0, date(2025, 1, 2)),
            "2": _allocator(mock_meter, "2", 50.0),
        }
    )
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert float(hass.states.get(total_id).state) == 3.0


async def test_the_total_device_cannot_be_removed_while_allocators_remain(
    hass: HomeAssistant, mock_brunata_client, mock_meter
):
    entry, _ = await _setup_meters(
        hass, mock_brunata_client, {"1": _allocator(mock_meter, "1", 100.5)}
    )
    device = MagicMock()
    device.identifiers = {(DOMAIN, f"{entry.entry_id}{ALLOCATOR_TOTAL_DEVICE_SUFFIX}")}

    assert not await async_remove_config_entry_device(hass, entry, device)

    mock_brunata_client.async_get_meters = AsyncMock(
        return_value={"12345": mock_meter}
    )
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert await async_remove_config_entry_device(hass, entry, device)


def _make_total(readings, unit="units"):
    with patch(
        "homeassistant.helpers.update_coordinator.CoordinatorEntity.__init__",
        return_value=None,
    ):
        entity = BrunataAllocatorTotalSensor(MagicMock(), "entry", readings, unit)
    entity.async_write_ha_state = MagicMock()
    return entity


async def _add_total(entity, last_extra=None):
    with patch(
        "homeassistant.helpers.update_coordinator.CoordinatorEntity.async_added_to_hass",
        AsyncMock(),
    ), patch.object(
        entity, "async_get_last_extra_data", AsyncMock(return_value=last_extra)
    ), patch.object(entity, "async_on_remove", MagicMock()):
        await entity.async_added_to_hass()


async def test_a_restored_total_counts_only_changes_since_its_baselines():
    """After a restart a meter that appears for the first time is not added."""
    readings = AllocatorReadings()
    readings.report("1", 100.5, "units")
    entity = _make_total(readings)

    await _add_total(entity, AllocatorTotalData(500.0, {"1": 100.5}))
    assert entity.native_value == 500.0

    readings.report("1", 101.0, "units")
    readings.report("2", 40.0, "units")
    assert entity.native_value == 500.5
    assert entity.extra_restore_state_data.as_dict() == {
        "total": 500.5,
        "baselines": {"1": 101.0, "2": 40.0},
    }


async def test_an_allocator_in_another_unit_is_left_out_of_the_total(mock_meter, caplog):
    readings = AllocatorReadings()
    readings.report("1", 100.0, "units")
    readings.report("2", 70.0, "Zenner units")
    entity = _make_total(readings)
    entity.coordinator = MagicMock()
    entity.coordinator.data = {
        "2": replace(_allocator(mock_meter, "2", 70.0), placement="Kitchen")
    }

    await _add_total(entity)
    readings.report("1", 101.0, "units")
    readings.report("2", 75.0, "Zenner units")
    assert entity.native_value == 1.0
    assert caplog.text.count("Radiator - Kitchen reports in 'Zenner units'") == 1


def test_unreadable_restored_total_data_is_ignored():
    assert AllocatorTotalData.from_dict({"total": "x", "baselines": {}}) is None
    assert AllocatorTotalData.from_dict({"total": True, "baselines": {}}) is None
    assert AllocatorTotalData.from_dict({"total": 1.0}) is None

