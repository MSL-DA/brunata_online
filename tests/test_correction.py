"""Test that a reading that was too high does not lock a sensor."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.const import UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.components.recorder.common import (
    async_wait_recording_done,
    do_adhoc_statistics,
)

from custom_components.brunata.allocator_total import AllocatorReadings
from custom_components.brunata.api import BrunataApiError, BrunataConnectionError
from custom_components.brunata.const import DOMAIN
from custom_components.brunata.sensor import BrunataRestoredData

from tests.test_sensor import _add_total, _make_entity, _make_total, _restore, _setup_meters

START = datetime(2026, 3, 10, 1, 1, tzinfo=UTC)


def _guard(hass, freezer, meter, answer=None):
    """A sensor, and a function that polls a reading taken on a day and hour."""
    coordinator = MagicMock()
    coordinator.data = {}
    coordinator.is_rate_limited = False
    coordinator.is_login_paused = False
    coordinator.client.async_get_daily_consumption = AsyncMock(
        **{"side_effect" if isinstance(answer, Exception) else "return_value": answer}
    )
    entity = _make_entity(coordinator, meter)
    entity.hass = hass
    entity.async_write_ha_state = MagicMock()

    async def _poll(value, day=10, hour=1, now=None, **changes):
        taken = datetime(2026, 3, day, hour, tzinfo=UTC)
        freezer.move_to(now or taken + timedelta(minutes=5))
        coordinator.data = {
            "12345": replace(
                meter,
                **{
                    "value": value,
                    "reading_time": taken,
                    "reading_date": taken.date(),
                    **changes,
                },
            )
        }
        entity._apply_latest_reading()
        await hass.async_block_till_done(wait_background_tasks=True)
        return entity.native_value

    return entity, coordinator, _poll


@pytest.fixture
async def allocator(hass, mock_meter):
    """A heat cost allocator, read in local days like the ones in Denmark."""
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    return replace(
        mock_meter,
        meter_type="Radiator",
        meter_type_code=1,
        unit="units",
        allocation_unit="O",
    )


async def test_a_too_high_reading_is_corrected_by_the_second_normal_one(
    hass: HomeAssistant, mock_meter, freezer
):
    entity, coordinator, poll = _guard(hass, freezer, mock_meter)
    await poll(150.0, hour=1)
    await poll(151.0, hour=2)
    assert await poll(1510.0, hour=3) == 1510.0
    assert await poll(152.0, hour=4) == 1510.0
    # The same reading again is not a second one.
    assert await poll(152.0, hour=4) == 1510.0
    assert await poll(152.5, hour=5) == 152.5
    # Not a new cycle: Home Assistant must subtract the difference.
    assert entity.last_reset is None
    # Brunata is only asked about allocators.
    coordinator.client.async_get_daily_consumption.assert_not_awaited()
    # And the guard still works afterwards.
    assert await poll(3.0, hour=6) == 152.5
    assert await poll(3.1, hour=7) == 152.5


async def test_several_too_high_readings_in_a_row_are_corrected(
    hass: HomeAssistant, mock_meter, freezer
):
    _, _, poll = _guard(hass, freezer, mock_meter)
    for hour, value in enumerate((150.0, 1500.0, 1501.0, 1502.0)):
        await poll(value, hour=hour)
    assert await poll(151.0, hour=5) == 1502.0
    assert await poll(151.0, hour=6) == 151.0


async def test_one_low_reading_changes_nothing(
    hass: HomeAssistant, mock_meter, freezer
):
    _, _, poll = _guard(hass, freezer, mock_meter)
    await poll(150.0, hour=1)
    await poll(155.0, hour=2)
    assert await poll(151.0, hour=3) == 155.0
    assert await poll(156.0, hour=4) == 156.0
    # Forgotten, so the next low reading is again the first.
    assert await poll(155.5, hour=5) == 156.0


async def test_a_reading_without_dates_is_confirmed_by_another_value(
    hass: HomeAssistant, mock_meter, freezer
):
    _, _, poll = _guard(hass, freezer, mock_meter)
    undated = {"reading_date": None, "reading_time": None}
    await poll(150.0, **undated)
    await poll(1500.0, **undated)
    assert await poll(151.0, **undated) == 1500.0
    assert await poll(151.0, **undated) == 1500.0
    assert await poll(152.0, **undated) == 152.0


async def test_a_sensor_stuck_before_the_update_is_freed(
    hass: HomeAssistant, mock_meter, freezer
):
    """Nothing is remembered yet, but the meter is the same and is never reset."""
    entity, _, poll = _guard(hass, freezer, mock_meter)
    entity._attr_native_value = 1510.0
    assert await poll(152.0, hour=1) == 1510.0
    assert await poll(152.1, hour=2) == 152.1


@pytest.mark.parametrize("missing", ["meter_no", "mounting_date"])
async def test_an_unidentified_meter_is_not_freed_without_an_earlier_reading(
    hass: HomeAssistant, mock_meter, freezer, missing
):
    """It could be a replacement that Brunata has not described yet."""
    entity, _, poll = _guard(hass, freezer, mock_meter)
    entity._attr_native_value = 1510.0
    for hour in (1, 2, 3):
        assert await poll(0.5, hour=hour, **{missing: None}) == 1510.0


async def test_a_stuck_allocator_waits_for_its_reset(
    hass: HomeAssistant, allocator, freezer
):
    """Without an earlier reading, a fall can be a reset Brunata declined."""
    entity, _, poll = _guard(hass, freezer, allocator, [1.0])
    entity._attr_native_value = 7750.0
    entity._last_reading_day = date(2026, 3, 10)
    for day in (10, 11, 12):
        assert await poll(776.0, day=day) == 7750.0


@pytest.mark.parametrize(
    "answer",
    [
        # Brunata left the mistake out of its figures.
        [1.0, 1.0],
        # Or shows it, with and without the negative day.
        [1.0, -6974.0],
        [6975.0, 0.0],
    ],
)
async def test_an_allocator_is_corrected_when_brunata_shows_no_reset(
    hass: HomeAssistant, allocator, freezer, answer
):
    entity, coordinator, poll = _guard(hass, freezer, allocator, answer)
    await poll(775.0, day=10)
    await poll(7750.0, day=11)
    assert await poll(776.0, day=11, hour=3) == 7750.0
    coordinator.client.async_get_daily_consumption.assert_not_awaited()
    await poll(777.0, day=12)
    assert entity.native_value == 777.0
    assert entity.last_reset is None
    coordinator.client.async_get_daily_consumption.assert_awaited_once_with(
        "12345",
        "O",
        dt_util.start_of_local_day(date(2026, 3, 10)),
        dt_util.start_of_local_day(date(2026, 3, 12)),
    )


async def test_an_allocator_reset_above_an_earlier_reading_is_still_a_reset(
    hass: HomeAssistant, allocator, freezer
):
    """A meter that stood at zero until just before its reset."""
    # 20 used before the reset and 3 after, with every day rounded down.
    entity, _, poll = _guard(hass, freezer, allocator, [0.0, 19.0, 3.0])
    await poll(0.0, day=10)
    await poll(20.0, day=11)
    assert await poll(3.0, day=12) == 20.0
    assert await poll(6.0, day=13) == 6.0
    assert entity.last_reset is not None


async def test_an_allocator_forgets_old_readings(
    hass: HomeAssistant, allocator, freezer
):
    """Hardly used: zero long ago does not make the reset a correction."""
    entity, _, poll = _guard(hass, freezer, allocator, [0.0, 0.0])
    for day, value in ((1, 0.0), (10, 1.0), (19, 2.0), (20, 2.0)):
        await poll(value, day=day)
    assert await poll(0.0, day=21) == 2.0
    assert await poll(0.0, day=22) == 0.0
    assert entity.last_reset is not None


async def test_the_answer_waits_for_the_day_to_end(
    hass: HomeAssistant, allocator, freezer
):
    _, coordinator, poll = _guard(hass, freezer, allocator, [1.0])
    await poll(775.0, hour=1)
    await poll(7750.0, hour=2)
    await poll(776.0, hour=3)
    assert await poll(777.0, hour=4) == 7750.0
    assert coordinator.client.async_get_daily_consumption.await_count == 1
    assert await poll(778.0, day=11) == 778.0


@pytest.mark.parametrize("answer", [None, [None], BrunataConnectionError("down")])
async def test_without_an_answer_an_allocator_is_corrected_after_two_days(
    hass: HomeAssistant, allocator, freezer, answer
):
    entity, _, poll = _guard(hass, freezer, allocator, answer)
    await poll(775.0, hour=1)
    await poll(7750.0, hour=2)
    await poll(776.0, hour=3)
    assert await poll(777.0, day=11) == 7750.0
    assert await poll(778.0, day=12) == 778.0
    assert entity.last_reset is None


async def test_a_429_starts_the_pause_and_no_question_is_asked_during_it(
    hass: HomeAssistant, allocator, freezer
):
    _, coordinator, poll = _guard(
        hass, freezer, allocator, BrunataApiError("slow down", 429, retry_after=60)
    )
    await poll(775.0, hour=1)
    await poll(7750.0, hour=2)
    await poll(776.0, hour=3)
    await poll(777.0, hour=4)
    coordinator.async_start_rate_limit_pause.assert_called_once_with(60)
    coordinator.is_rate_limited = True
    await poll(778.0, hour=5)
    assert coordinator.client.async_get_daily_consumption.await_count == 1


async def test_a_replaced_meter_starts_a_new_cycle(
    hass: HomeAssistant, mock_meter, freezer
):
    entity, _, poll = _guard(hass, freezer, mock_meter)
    await poll(150.0, hour=1)
    await poll(151.0, hour=2)
    assert entity.last_reset is None
    assert await poll(0.4, hour=3, meter_no="M999") == 0.4
    assert entity.last_reset == dt_util.utcnow()
    # The old meter's readings say nothing about the new one.
    assert entity._earlier_readings == []


async def test_the_guard_survives_a_restart(
    hass: HomeAssistant, mock_meter, freezer
):
    """Also when the sensor was unavailable: that state has no value or date."""
    before, _, poll = _guard(hass, freezer, mock_meter)
    await poll(200.0, hour=0)
    await poll(0.5, hour=1, meter_no="M999")
    await poll(1.0, hour=2, meter_no="M999")
    await poll(10.0, hour=3, meter_no="M999")
    stored = BrunataRestoredData.from_dict(before.extra_restore_state_data.as_dict())
    stored.native_value = 10.0
    stored.native_unit_of_measurement = UnitOfVolume.CUBIC_METERS

    entity, _, poll = _guard(hass, freezer, mock_meter)
    await _restore(entity, MagicMock(state="unavailable", attributes={}), stored)

    assert entity.native_value == 10.0
    assert entity._last_reading_day == date(2026, 3, 10)
    assert entity.extra_state_attributes["reading_date"] == "2026-03-10"
    assert entity.last_reset == before.last_reset is not None
    assert entity._earlier_readings == before._earlier_readings
    # A wrong low value after the restart is not taken for the meter's.
    assert await poll(0.1, hour=4, meter_no="M999") == 10.0


async def test_an_unavailable_state_in_an_old_store_is_not_restored(mock_meter):
    """Without the reading date a reset could not be recognised."""
    stored = MagicMock()
    stored.as_dict.return_value = {
        "meter_no": "M12345",
        "mounting_date": None,
        "native_value": 99.0,
        "native_unit_of_measurement": UnitOfVolume.CUBIC_METERS,
    }
    coordinator = MagicMock()
    coordinator.data = {}
    entity = _make_entity(coordinator, mock_meter)
    await _restore(entity, MagicMock(state="unavailable", attributes={}), stored)
    assert entity.native_value is None


def test_unreadable_earlier_readings_are_skipped():
    restored = BrunataRestoredData.from_dict(
        {
            "meter_no": None,
            "mounting_date": None,
            "earlier_readings": [["2026-03-10", 1.0], [None, 2], ["x"], None, ["a", "b"]],
        }
    )
    assert restored.earlier_readings == [(date(2026, 3, 10), 1.0), (None, 2.0)]


async def test_the_allocator_total_subtracts_a_correction():
    readings = AllocatorReadings()
    readings.report("1", 775.0, "units")
    entity = _make_total(readings)
    await _add_total(entity)
    readings.report("1", 7750.0, "units")
    readings.report("1", 777.0, "units", correction=True)
    assert entity.native_value == 2.0
    # The mark is used up: the next fall is a new cycle.
    readings.report("1", 3.0, "units")
    assert entity.native_value == 5.0
    assert entity.last_reset is None


@pytest.mark.parametrize(
    ("values", "changes", "consumption"),
    [
        # A correction is subtracted.
        ([150.0, 151.0, 1510.0, 152.0, 153.0], {}, 3.0),
        # A replaced meter starts from zero.
        ([150.0, 151.0, 0.5, 1.5], {"meter_no": "M999"}, 2.5),
    ],
)
async def test_the_statistics_are_right_afterwards(
    recorder_mock,
    hass: HomeAssistant,
    mock_brunata_client,
    mock_meter,
    freezer,
    values,
    changes,
    consumption,
):
    """Home Assistant's own statistics, not our idea of them."""
    entry = None
    for index, value in enumerate(values):
        now = START + timedelta(hours=index)
        freezer.move_to(now)
        meter = replace(
            mock_meter,
            value=value,
            reading_time=now,
            reading_date=now.date(),
            **(changes if index >= 2 else {}),
        )
        if entry is None:
            entry, _ = await _setup_meters(hass, mock_brunata_client, {"12345": meter})
        else:
            mock_brunata_client.async_get_meters = AsyncMock(
                return_value={"12345": meter}
            )
            await entry.runtime_data.async_refresh()
            await hass.async_block_till_done()
        await async_wait_recording_done(hass)
        do_adhoc_statistics(hass, start=now.replace(minute=0))
        await async_wait_recording_done(hass)

    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, "brunata_12345_consumption"
    )
    rows = await hass.async_add_executor_job(
        lambda: statistics_during_period(
            hass, START - timedelta(hours=1), None, {entity_id}, "5minute", None, {"sum"}
        )
    )
    assert rows[entity_id][-1]["sum"] == pytest.approx(consumption)
