"""Support for Brunata meters."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from collections.abc import Callable
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
    UnitOfEnergy,
    UnitOfVolume,
)
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import BrunataConfigEntry, BrunataDataUpdateCoordinator
from .api import (
    BASE_URL,
    BrunataApiError,
    BrunataError,
    BrunataMeter,
    format_date,
    parse_reading_date,
    parse_timestamp,
)
from .const import (
    ALLOCATOR_TOTAL_DEVICE_SUFFIX,
    DEVICE_ID_PREFIX,
    DOMAIN,
    HEAT_COST_ALLOCATOR_TYPE,
)

_LOGGER = logging.getLogger(__name__)

# Meter types Brunata zeroes once a year: the heat cost allocator. The reset
# date follows the building's billing period (1 January on some accounts,
# 1 June on another, issue #88). Matched on the code, not the translated name.
ANNUAL_RESET_METER_TYPES = frozenset({HEAT_COST_ALLOCATOR_TYPE})


# How long a fall waits for a second low reading before Brunata is asked anyway,
# and for Brunata's answer before the turn of the year is used instead or the
# user is warned.
_UNDECIDED_AFTER = timedelta(days=2)

# Brunata may round its daily figures, while the readings carry one decimal.
_CONSUMPTION_TOLERANCE = 1.0


def _consumption_shows_reset(
    days: list[float | None] | None, new_value: float
) -> bool | None:
    """Return whether Brunata's daily consumption explains a fall as a reset.

    The last day is the day of the fall. No day may be negative, and the new
    reading may not exceed the consumption over the period. None means Brunata
    has not said yet: the day of the fall has no figure, or a null day could
    still make up the difference.
    """
    if not days:
        return None
    known = [day for day in days if day is not None]
    if any(day < 0 for day in known):
        return False
    if days[-1] is None:
        return None
    if new_value <= sum(known) + _CONSUMPTION_TOLERANCE:
        return True
    return None if None in days else False


# Brunata's unit names, lowercased, mapped to Home Assistant's constants.
# Anything else passes through as Brunata spells it, with no device class.
UNIT_MAP: dict[str, str] = {
    # Volume
    "m3": UnitOfVolume.CUBIC_METERS,
    "m³": UnitOfVolume.CUBIC_METERS,
    "liter": UnitOfVolume.LITERS,
    "l": UnitOfVolume.LITERS,
    # Energy
    "wh": UnitOfEnergy.WATT_HOUR,
    "kwh": UnitOfEnergy.KILO_WATT_HOUR,
    "mwh": UnitOfEnergy.MEGA_WATT_HOUR,
    "j": UnitOfEnergy.JOULE,
    "kj": UnitOfEnergy.KILO_JOULE,
    "mj": UnitOfEnergy.MEGA_JOULE,
    "gj": UnitOfEnergy.GIGA_JOULE,
    "kcal": UnitOfEnergy.KILO_CALORIE,
    "mcal": UnitOfEnergy.MEGA_CALORIE,
    "gcal": UnitOfEnergy.GIGA_CALORIE,
}

VOLUME_UNITS = (UnitOfVolume.CUBIC_METERS, UnitOfVolume.LITERS)
ENERGY_UNITS = (
    UnitOfEnergy.WATT_HOUR,
    UnitOfEnergy.KILO_WATT_HOUR,
    UnitOfEnergy.MEGA_WATT_HOUR,
    UnitOfEnergy.JOULE,
    UnitOfEnergy.KILO_JOULE,
    UnitOfEnergy.MEGA_JOULE,
    UnitOfEnergy.GIGA_JOULE,
    UnitOfEnergy.KILO_CALORIE,
    UnitOfEnergy.MEGA_CALORIE,
    UnitOfEnergy.GIGA_CALORIE,
)

# Every allocator unit in Brunata's table contains this ("units", "Zenner
# units", ...). A count that only climbs.
ALLOCATOR_UNIT_MARKER = "unit"


def _is_cumulative_unit(canonical: str | None, raw_unit: str) -> bool:
    """Return True for volume, energy and allocator units.

    An unknown unit is not cumulative: summing it, and freezing it the first
    time it fell, would be the worse mistake.
    """
    if canonical in VOLUME_UNITS or canonical in ENERGY_UNITS:
        return True

    return ALLOCATOR_UNIT_MARKER in raw_unit.lower()


def _known_and_changed(old: Any, new: Any) -> bool:
    """Return True only if both values are known and differ.

    A missing value is not a replaced meter.
    """
    return old is not None and new is not None and old != new


def _device_name(meter_type: str, placement: str | None, meter_id: str) -> str:
    """Name a meter's device after its placement, or its id if it has none."""
    if placement:
        return f"{meter_type} - {placement}"
    return f"{meter_type} ({meter_id})"


def _as_date(value: date | datetime | str | None) -> date | None:
    """Return a reading date as a date, or None if it cannot be parsed."""
    # datetime first: it subclasses date.
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return parse_reading_date(value)


@dataclass
class BrunataRestoredData(ExtraStoredData):
    """The cached value in its native unit, and the meter it came from.

    The meter number and mounting date are restored so a replacement made while
    Home Assistant was down is still recognised. Kept out of the state
    attributes. The value and unit use the keys RestoreSensor reads.
    """

    meter_no: str | None
    mounting_date: str | None
    native_value: float | None = None
    native_unit_of_measurement: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """Serialise for the restore store."""
        return {
            "meter_no": self.meter_no,
            "mounting_date": self.mounting_date,
            "native_value": self.native_value,
            "native_unit_of_measurement": self.native_unit_of_measurement,
        }

    @classmethod
    def from_dict(cls, restored: dict[str, Any]) -> BrunataRestoredData | None:
        """Rebuild the meter's identity, or None if its keys are missing.

        The value is read through RestoreSensor.async_get_last_sensor_data().
        """
        if not isinstance(restored, dict):
            return None
        if "meter_no" not in restored or "mounting_date" not in restored:
            return None
        return cls(restored["meter_no"], restored["mounting_date"])


class AllocatorReadings:
    """The accepted readings of an account's heat cost allocators.

    Written by each allocator's consumption sensor, read by the total sensor.
    """

    def __init__(self) -> None:
        """Initialize."""
        self.values: dict[str, float] = {}
        self.units: dict[str, str] = {}
        self._listener: Callable[[], None] | None = None

    @callback
    def report(self, meter_id: str, value: float, unit: str) -> None:
        """Record a meter's accepted value and tell the total sensor."""
        if self.values.get(meter_id) == value and self.units.get(meter_id) == unit:
            return
        self.values[meter_id] = value
        self.units[meter_id] = unit
        if self._listener is not None:
            self._listener()

    @callback
    def set_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Register the total sensor. Returns a function that removes it."""
        self._listener = listener

        def _remove() -> None:
            self._listener = None

        return _remove


@dataclass(frozen=True, slots=True)
class AllocatorTotalData(ExtraStoredData):
    """The total and the last value counted for each meter."""

    total: float
    baselines: dict[str, float]

    def as_dict(self) -> dict[str, Any]:
        """Serialise for the restore store."""
        return {"total": self.total, "baselines": dict(self.baselines)}

    @classmethod
    def from_dict(cls, restored: dict[str, Any]) -> AllocatorTotalData | None:
        """Rebuild from the restore store, or None if it cannot be read."""
        if not isinstance(restored, dict):
            return None
        total = restored.get("total")
        baselines = restored.get("baselines")
        if (
            not isinstance(total, (int, float))
            or isinstance(total, bool)
            or not isinstance(baselines, dict)
        ):
            return None
        try:
            return cls(
                float(total),
                {str(key): float(value) for key, value in baselines.items()},
            )
        except (TypeError, ValueError):
            return None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BrunataConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensor platform for one Brunata account."""
    coordinator = entry.runtime_data
    _LOGGER.debug("Brunata sensor platform starting for entry %s", entry.entry_id)

    known_meter_ids = coordinator.known_meter_ids
    allocator_readings = AllocatorReadings()
    total_added = False

    @callback
    def _register_unseen_meters() -> None:
        """Add entities for meters not registered in this run.

        Runs after every poll, since meters can appear later. After a restart
        every meter is registered again; Home Assistant matches them to the
        existing entities by unique id.
        """
        nonlocal total_added
        unseen = [
            (meter_id, meter)
            for meter_id, meter in (coordinator.data or {}).items()
            if meter_id not in known_meter_ids
        ]
        if not unseen:
            return

        entities: list[SensorEntity] = []
        for meter_id, meter in unseen:
            known_meter_ids.add(meter_id)
            entities.extend(
                (
                    BrunataSensor(coordinator, meter, allocator_readings),
                    BrunataReadingTimeSensor(coordinator, meter),
                )
            )

        if not total_added:
            allocator = next(
                (
                    meter
                    for _, meter in unseen
                    if meter.meter_type_code == HEAT_COST_ALLOCATOR_TYPE
                ),
                None,
            )
            if allocator is not None:
                total_added = True
                entities.append(
                    BrunataAllocatorTotalSensor(
                        coordinator,
                        entry.entry_id,
                        allocator_readings,
                        allocator.unit.strip(),
                    )
                )

        _LOGGER.debug(
            "Registering %s entities for %s meter(s) not yet registered: %s",
            len(entities),
            len(unseen),
            ", ".join(meter_id for meter_id, _ in unseen),
        )
        async_add_entities(entities)

    _register_unseen_meters()
    entry.async_on_unload(coordinator.async_add_listener(_register_unseen_meters))


class BrunataSensor(CoordinatorEntity[BrunataDataUpdateCoordinator], RestoreSensor):
    """Representation of a Brunata meter."""

    _attr_has_entity_name = True
    _attr_translation_key = "consumption"

    def __init__(
        self,
        coordinator: BrunataDataUpdateCoordinator,
        meter: BrunataMeter,
        allocator_readings: AllocatorReadings | None = None,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._meter_id = meter.meter_id
        # Only heat cost allocators feed the total sensor.
        self._allocator_readings = (
            allocator_readings
            if meter.meter_type_code == HEAT_COST_ALLOCATOR_TYPE
            else None
        )
        # The statistics hang on this string. Not built from DEVICE_ID_PREFIX,
        # so changing that prefix cannot rename the sensor.
        self._attr_unique_id = f"brunata_{self._meter_id}_consumption"
        # Identify the physical device; a change means it was replaced.
        self._meter_no = meter.meter_no
        self._mounting_date: datetime | None = meter.mounting_date
        self._transmitting: bool | None = meter.transmitting
        self._decrease_warned = False
        self._reset_check_task: asyncio.Task[None] | None = None
        # The first reading below the baseline, as (baseline day, baseline
        # value, day, value). Brunata is asked about this one, not the newest:
        # the newest day never has a figure while readings keep coming.
        self._pending_fall: tuple[date, float, date, float] | None = None
        self._pending_fall_time: datetime | None = None
        # True once a newer reading is below the baseline too.
        self._fall_repeated = False
        # The outcome for a fall, tied to the baseline it was asked from. A
        # declined fall is not asked about again; one Brunata has no figures
        # for yet is.
        self._reset_confirmed: tuple[date, float, date] | None = None
        self._reset_declined: tuple[date, float, date, float] | None = None
        # The last accepted reading. Only changed in _apply_latest_reading().
        self._attr_native_value = None
        # As an ISO string for the attribute, and as a date for comparisons.
        self._last_reading_date: str | None = None
        self._last_reading_day: date | None = None

        raw_unit = meter.unit.strip()
        self._raw_unit = raw_unit
        unit = UNIT_MAP.get(raw_unit.lower())

        if unit is not None:
            self._attr_native_unit_of_measurement = unit
        else:
            # Allocator units and other units without a Home Assistant
            # constant get no device class, which Home Assistant would reject.
            self._attr_native_unit_of_measurement = raw_unit

        # Water and energy get their icon from the device class.
        if unit in VOLUME_UNITS:
            self._attr_device_class = SensorDeviceClass.WATER
        elif unit in ENERGY_UNITS:
            self._attr_device_class = SensorDeviceClass.ENERGY
        else:
            self._attr_icon = "mdi:gauge"

        self._cumulative = _is_cumulative_unit(
            unit, self._attr_native_unit_of_measurement or ""
        )
        self._attr_state_class = (
            SensorStateClass.TOTAL_INCREASING
            if self._cumulative
            else SensorStateClass.MEASUREMENT
        )
        # Display only. Allocators show one decimal, because Brunata states 0
        # while the readings carry one.
        if ALLOCATOR_UNIT_MARKER in raw_unit.lower():
            self._attr_suggested_display_precision = 1
        elif meter.decimals is not None:
            self._attr_suggested_display_precision = meter.decimals
        elif unit in VOLUME_UNITS:
            self._attr_suggested_display_precision = 3
        elif unit in ENERGY_UNITS:
            self._attr_suggested_display_precision = 2
        else:
            self._attr_suggested_display_precision = 0

        self._resets_annually = meter.meter_type_code in ANNUAL_RESET_METER_TYPES

        # Kept to notice when the meter is relabelled in Brunata Online.
        self._placement = meter.placement
        self._device_name = _device_name(
            meter.meter_type, meter.placement, self._meter_id
        )
        self._device_model = meter.meter_type
        self._attr_device_info = dr.DeviceInfo(
            identifiers={(DOMAIN, f"{DEVICE_ID_PREFIX}{self._meter_id}")},
            name=self._device_name,
            manufacturer="Brunata",
            model=self._device_model,
            configuration_url=BASE_URL,
            # Shown to the owner; redacted only in diagnostics.
            serial_number=meter.meter_no,
        )
        _LOGGER.debug(
            "Consumption entity built for meter %s (%s), shown as %r",
            self._meter_id,
            self._device_model,
            self._device_name,
        )

    async def async_added_to_hass(self) -> None:
        """Restore the last reading and the baseline for the decrease guard."""
        await super().async_added_to_hass()

        last_extra = await self.async_get_last_extra_data()
        if last_extra is not None:
            restored_extra = BrunataRestoredData.from_dict(last_extra.as_dict())
            if restored_extra is not None:
                self._meter_no = restored_extra.meter_no
                self._mounting_date = parse_timestamp(
                    restored_extra.mounting_date
                )

        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.state not in (
            None,
            STATE_UNKNOWN,
            STATE_UNAVAILABLE,
        ):
            restored = await self._async_restored_native_value(last_state)
            if restored is not None:
                self._attr_native_value = restored
                restored_date = last_state.attributes.get("reading_date")
                self._last_reading_date = format_date(restored_date)
                self._last_reading_day = _as_date(restored_date)

        self._apply_latest_reading()
        self._report_allocator_reading()

    async def _async_restored_native_value(self, last_state: State) -> float | None:
        """Return the stored value, or None if it is not in the native unit.

        The state is in the unit the user chose to display, so the native value
        is stored separately. Stores written before that have only the state. A
        value in another unit is dropped: read as native it would be wrong by
        the conversion factor and block every later reading.
        """
        native_unit = self._attr_native_unit_of_measurement
        stored = await self.async_get_last_sensor_data()
        if stored is not None:
            raw, unit = stored.native_value, stored.native_unit_of_measurement
        else:
            raw = last_state.state
            unit = last_state.attributes.get(ATTR_UNIT_OF_MEASUREMENT, native_unit)

        if unit != native_unit:
            _LOGGER.debug(
                "Meter %s: ignoring restored value %r in %s, expected %s",
                self._meter_id,
                raw,
                unit,
                native_unit,
            )
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            _LOGGER.debug(
                "Meter %s: ignoring non-numeric restored value %r", self._meter_id, raw
            )
            return None

    async def async_will_remove_from_hass(self) -> None:
        """Abandon a question to Brunata that nobody is left to act on."""
        if self._reset_check_task is not None:
            self._reset_check_task.cancel()
            self._reset_check_task = None
        await super().async_will_remove_from_hass()

    @property
    def extra_restore_state_data(self) -> BrunataRestoredData:
        """Persist the cached value and the identity of the meter it came from."""
        return BrunataRestoredData(
            meter_no=self._meter_no,
            mounting_date=(
                self._mounting_date.isoformat()
                if self._mounting_date is not None
                else None
            ),
            native_value=self._attr_native_value,
            native_unit_of_measurement=self._attr_native_unit_of_measurement,
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._apply_latest_reading()
        super()._handle_coordinator_update()

    @callback
    def _apply_latest_reading(self) -> None:
        """Fold the coordinator's latest reading into the cached state.

        Without a new reading the cached value stays, so the sensor keeps its
        value and the statistics get no gap.
        """
        meter = (self.coordinator.data or {}).get(self._meter_id)
        if meter is None:
            # No longer reported: keep the reading, but transmitting is unknown.
            self._transmitting = None
            return

        # Metadata is refreshed even if the reading is rejected below.
        self._placement = meter.placement
        self._transmitting = meter.transmitting

        name = _device_name(meter.meter_type, meter.placement, self._meter_id)
        model = meter.meter_type
        if name != self._device_name or model != self._device_model:
            self._device_name = name
            self._device_model = model
            self._async_update_device_registry(name, model)

        if meter.value is None or not self._accept_reading(meter):
            return

        # The baseline moves, so earlier warnings and answers no longer apply.
        self._decrease_warned = False
        self._pending_fall = None
        self._reset_confirmed = None
        self._reset_declined = None
        self._attr_native_value = meter.value
        # Only known values replace the baseline.
        if meter.meter_no is not None:
            self._meter_no = meter.meter_no
        if meter.mounting_date is not None:
            self._mounting_date = meter.mounting_date

        # An undated reading keeps the old date, or the reset check would lose
        # its baseline.
        if meter.reading_date is not None:
            self._last_reading_date = format_date(meter.reading_date)
            self._last_reading_day = meter.reading_date

        self._report_allocator_reading()

    @callback
    def _report_allocator_reading(self) -> None:
        """Pass the accepted value on to the total sensor, if this is an allocator."""
        if self._allocator_readings is None or self._attr_native_value is None:
            return
        self._allocator_readings.report(
            self._meter_id, float(self._attr_native_value), self._raw_unit
        )

    @callback
    def _async_update_device_registry(self, name: str, model: str) -> None:
        """Write a changed device name and model to the device registry.

        DeviceInfo is only read when the entity is added. A name the user set
        in Home Assistant is kept, since it is stored as name_by_user.
        """
        device = self.device_entry
        if device is None:
            return

        _LOGGER.debug(
            "Meter %s was relabelled: setting device name to %r and model to %r",
            self._meter_id,
            name,
            model,
        )
        dr.async_get(self.hass).async_update_device(device.id, name=name, model=model)

    def _accept_reading(self, meter: BrunataMeter) -> bool:
        """Decide whether a reading should replace the cached value.

        An increase is accepted, unless it is a heat cost allocator's reading
        from before the last accepted one: after a reset, an old reading would
        count the whole year again. A decrease is accepted only when:

        1. the meter number or mounting date changed (any meter type); or
        2. Brunata's daily consumption confirms a heat cost allocator reset, on
           any date. The reading is held back until a second reading bears
           it out and Brunata has the figures.
           The turn of the year decides only if Brunata cannot be asked or has
           not answered in time.

        Anything else is rejected, since a false fall would be counted as
        consumption when the value climbs back.
        """
        previous = self._attr_native_value
        value = meter.value

        if previous is None:
            return True

        if value >= previous:
            return not self._is_outdated(meter.reading_date)

        if not self._cumulative:
            return True

        number_changed = _known_and_changed(self._meter_no, meter.meter_no)
        mounting_changed = _known_and_changed(
            self._mounting_date, meter.mounting_date
        )
        if number_changed or mounting_changed:
            # The meter numbers are not logged; they identify a device at an
            # address.
            signals = []
            if number_changed:
                signals.append("meter number changed")
            if mounting_changed:
                signals.append(
                    f"mounting date {self._mounting_date} -> {meter.mounting_date}"
                )
            _LOGGER.info(
                "Meter %s was replaced (%s): accepting the reset from %s to %s",
                self._meter_id,
                ", ".join(signals),
                previous,
                value,
            )
            return True

        if self._resets_annually:
            if self._is_outdated(meter.reading_date):
                return False

            if self._can_ask_brunata(meter):
                if self._reset_is_confirmed(meter.reading_date):
                    accepted = True
                elif self._ask_brunata_about_reset(meter):
                    # The answer arrives later, and a "no" is logged there.
                    return False
                else:
                    accepted = False
            else:
                accepted = self._is_annual_reset(meter.reading_date)

            if accepted:
                _LOGGER.info(
                    "Meter %s annual reset accepted: %s -> %s (reading date %s)",
                    self._meter_id,
                    previous,
                    value,
                    meter.reading_date,
                )
                return True

        self._warn_about_decrease(previous, value, meter.reading_date)
        return False

    def _is_outdated(self, reading_date: date | None) -> bool:
        """Return True for an allocator reading from before the last accepted one.

        A last date in the future is a mistake, and must not block the rest.
        """
        last_day = self._last_reading_day
        return (
            self._resets_annually
            and reading_date is not None
            and last_day is not None
            and reading_date < last_day <= dt_util.now().date()
        )

    def _warn_about_decrease(
        self, previous: float, value: float, reading_date: date | None
    ) -> None:
        """Log a rejected decrease once, until a reading is accepted again."""
        if self._decrease_warned:
            return
        self._decrease_warned = True
        _LOGGER.warning(
            "Meter %s reported a decrease (%s -> %s on %s) that is neither "
            "a replacement nor an annual reset — keeping the previous "
            "value. If the meter really was reset, check it in Brunata "
            "Online. Further rejections will not be logged until a reading "
            "is accepted again.",
            self._meter_id,
            previous,
            value,
            reading_date,
        )

    def _reset_is_confirmed(self, reading_date: date | None) -> bool:
        """Return True if a reset from the current baseline has been confirmed."""
        confirmed = self._reset_confirmed
        if confirmed is None or reading_date is None:
            return False
        baseline_day, baseline_value, fall_day = confirmed
        return (
            baseline_day == self._last_reading_day
            and baseline_value == self._attr_native_value
            and reading_date >= fall_day
        )

    @staticmethod
    def _waited_long_enough(fall_day: date) -> bool:
        """Return True once a fall has been undecided for two days."""
        return dt_util.now().date() - fall_day >= _UNDECIDED_AFTER

    def _can_ask_brunata(self, meter: BrunataMeter) -> bool:
        """Return True if the consumption lookup has what it needs."""
        return (
            self.hass is not None
            and self._last_reading_day is not None
            and meter.reading_date is not None
            and meter.allocation_unit is not None
        )

    def _ask_brunata_about_reset(self, meter: BrunataMeter) -> bool:
        """Ask Brunata in the background whether a fall is the reset.

        Only called when _can_ask_brunata() is True. Returns True while the
        fall is undecided, and False once Brunata has declined it.

        A single low reading may be a mistake, so Brunata is not asked until a
        newer reading is low too. Meters in use are read many times a day, idle
        ones and some accounts only once. Without a newer reading it is asked
        after two days.
        """
        fall = (
            self._last_reading_day,
            self._attr_native_value,
            meter.reading_date,
            meter.value,
        )
        if self._reset_declined == fall:
            return False
        if self._pending_fall is None:
            self._pending_fall = fall
            self._pending_fall_time = meter.reading_time
            self._fall_repeated = False
        elif meter.reading_date > self._pending_fall[2] or (
            self._pending_fall_time is not None
            and meter.reading_time is not None
            and meter.reading_time > self._pending_fall_time
        ):
            self._fall_repeated = True
        question = self._pending_fall
        baseline_day, baseline_value, fall_day, fall_value = question

        if (
            self._reset_check_task is not None
            or self.coordinator.is_rate_limited
            or not (self._fall_repeated or self._waited_long_enough(fall_day))
        ):
            return True

        _LOGGER.debug(
            "Meter %s fell from %s to %s on %s; asking Brunata Online whether that "
            "was the annual reset",
            self._meter_id,
            baseline_value,
            fall_value,
            fall_day,
        )
        # Not eager, so the answer cannot arrive inside this update.
        self._reset_check_task = self.hass.async_create_background_task(
            self._async_check_reset(question, meter.allocation_unit),
            name=f"brunata reset check {self._meter_id}",
            eager_start=False,
        )
        return True

    async def _async_check_reset(
        self, question: tuple[date, float, date, float], allocation_unit: str
    ) -> None:
        """Ask Brunata for its consumption over a fall, and act on the answer.

        Whole local days from the baseline to the fall. A failed request or
        missing figures is not an answer; the next poll asks again.
        """
        baseline_day, baseline_value, fall_day, value = question
        days: list[float | None] | None = None
        try:
            days = await self.coordinator.client.async_get_daily_consumption(
                self._meter_id,
                allocation_unit,
                dt_util.start_of_local_day(baseline_day),
                dt_util.start_of_local_day(fall_day + timedelta(days=1)),
            )
        except BrunataError as err:
            if isinstance(err, BrunataApiError) and err.status == 429:
                self.coordinator.async_start_rate_limit_pause(err.retry_after)
            _LOGGER.debug(
                "Meter %s: could not ask Brunata Online about the fall, will ask "
                "again at the next poll: %s",
                self._meter_id,
                err,
            )
        finally:
            self._reset_check_task = None

        if (self._last_reading_day, self._attr_native_value) != (
            baseline_day,
            baseline_value,
        ):
            # The baseline moved while the question was out.
            return

        # Fewer days than asked for is not a complete answer.
        if days is not None and len(days) <= (fall_day - baseline_day).days:
            days = [*days, None]

        is_reset = _consumption_shows_reset(days, value)
        if is_reset is False and dt_util.now().date() <= fall_day:
            # The figure for the current day is still changing.
            is_reset = None
        if is_reset is None:
            _LOGGER.debug(
                "Meter %s: Brunata Online has no complete consumption for the fall yet, "
                "will ask again at the next poll",
                self._meter_id,
            )
            if not self._waited_long_enough(fall_day):
                return
            if not self._is_annual_reset(fall_day):
                self._warn_about_decrease(baseline_value, value, fall_day)
                return
        elif not is_reset:
            self._pending_fall = None
            self._reset_declined = question
            self._warn_about_decrease(baseline_value, value, fall_day)
            return

        self._reset_confirmed = (baseline_day, baseline_value, fall_day)
        self._apply_latest_reading()
        self.async_write_ha_state()

    def _is_annual_reset(self, reading_date: date | None) -> bool:
        """Return True if a decrease on this date crosses the turn of the year.

        Used only when Brunata's consumption gives no answer, since the reset
        can fall on any date.

        Compares calendar years with the last accepted reading, since the first
        reading after the reset can arrive days later. Only without a previous
        date does it fall back to the 31 December-January window.
        """
        if reading_date is None:
            return False

        last_day = self._last_reading_day
        if last_day is not None:
            return reading_date.year > last_day.year

        return reading_date.month == 1 or (
            reading_date.month == 12 and reading_date.day == 31
        )

    @property
    def available(self) -> bool:
        """Available while Brunata still reports this meter.

        A failed update does not make the sensor unavailable; neither does a
        unit that did not resolve this poll.
        """
        if self._attr_native_value is None:
            return False
        return _meter_still_reported(self.coordinator, self._meter_id)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the state attributes."""
        attributes: dict[str, Any] = {}
        if self._last_reading_date is not None:
            attributes["reading_date"] = self._last_reading_date
        if self._placement is not None:
            attributes["placement"] = self._placement
        if self._transmitting is not None:
            attributes["transmitting"] = self._transmitting
        return attributes


def _meter_still_reported(
    coordinator: BrunataDataUpdateCoordinator, meter_id: str
) -> bool:
    """Return True while Brunata still lists this meter. Shared by both sensors."""
    data = coordinator.data
    if data is None or meter_id in data:
        return True
    return meter_id in coordinator.last_parse.unresolved_unit_meter_ids


class BrunataReadingTimeSensor(
    CoordinatorEntity[BrunataDataUpdateCoordinator], SensorEntity
):
    """When Brunata's latest reading for a meter was taken (issue #89).

    Shown whether or not the consumption sensor accepted the value.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "reading_time"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, coordinator: BrunataDataUpdateCoordinator, meter: BrunataMeter
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._meter_id = meter.meter_id
        self._attr_unique_id = f"brunata_{self._meter_id}_reading_time"
        # Identifiers only; the consumption sensor owns the device details.
        self._attr_device_info = dr.DeviceInfo(
            identifiers={(DOMAIN, f"{DEVICE_ID_PREFIX}{self._meter_id}")}
        )
        self._attr_native_value: datetime | None = meter.reading_time

    @callback
    def _handle_coordinator_update(self) -> None:
        """Follow the latest reading time, keeping the last one known."""
        meter = (self.coordinator.data or {}).get(self._meter_id)
        if meter is not None and meter.reading_time is not None:
            self._attr_native_value = meter.reading_time
        super()._handle_coordinator_update()

    @property
    def available(self) -> bool:
        """Available on the same terms as the consumption sensor."""
        if self._attr_native_value is None:
            return False
        return _meter_still_reported(self.coordinator, self._meter_id)


class BrunataAllocatorTotalSensor(
    CoordinatorEntity[BrunataDataUpdateCoordinator], RestoreEntity, SensorEntity
):
    """The combined consumption of all heat cost allocators on the account.

    Counts what the allocators' own sensors accept: an increase adds the
    difference, and a fall (an annual reset or a replaced meter, both already
    accepted by that sensor) adds the new value. The total therefore never
    falls, so a reset that the allocators report at different times cannot be
    counted twice in the statistics.

    Starts at 0 when it is first created; a meter's first reading is only its
    baseline.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "allocator_total"
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_suggested_display_precision = 1
    _attr_icon = "mdi:radiator"

    def __init__(
        self,
        coordinator: BrunataDataUpdateCoordinator,
        entry_id: str,
        readings: AllocatorReadings,
        unit: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._readings = readings
        self._unit = unit
        self._attr_native_unit_of_measurement = unit
        self._attr_unique_id = f"brunata_{entry_id}_allocator_total"
        self._attr_device_info = dr.DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}{ALLOCATOR_TOTAL_DEVICE_SUFFIX}")},
            translation_key="heat_cost_allocators",
            manufacturer="Brunata",
            configuration_url=BASE_URL,
        )
        self._total: float | None = None
        self._baselines: dict[str, float] = {}
        self._other_units_logged: set[str] = set()

    async def async_added_to_hass(self) -> None:
        """Restore the total and start following the allocators."""
        await super().async_added_to_hass()

        last_extra = await self.async_get_last_extra_data()
        if last_extra is not None:
            restored = AllocatorTotalData.from_dict(last_extra.as_dict())
            if restored is not None:
                self._total = restored.total
                self._baselines = dict(restored.baselines)

        self.async_on_remove(self._readings.set_listener(self._async_readings_changed))
        self._fold_readings()

    @property
    def extra_restore_state_data(self) -> AllocatorTotalData | None:
        """Persist the total and the last value counted for each meter."""
        if self._total is None:
            return None
        return AllocatorTotalData(self._total, dict(self._baselines))

    @callback
    def _async_readings_changed(self) -> None:
        """Fold in a changed reading and write the new total."""
        self._fold_readings()
        self.async_write_ha_state()

    @callback
    def _fold_readings(self) -> None:
        """Add every allocator's change since it was last counted."""
        total = self._total or 0.0
        for meter_id, value in self._readings.values.items():
            unit = self._readings.units.get(meter_id)
            if unit != self._unit:
                if meter_id not in self._other_units_logged:
                    self._other_units_logged.add(meter_id)
                    _LOGGER.warning(
                        "Heat cost allocator %s reports in %r, not %r like the "
                        "others; it is left out of the total",
                        meter_id,
                        unit,
                        self._unit,
                    )
                continue
            # A meter's first reading is only its baseline.
            baseline = self._baselines.get(meter_id)
            if baseline is not None and value > baseline:
                total += value - baseline
            elif baseline is not None and value < baseline:
                total += value
            self._baselines[meter_id] = value
        if self._total is None and not self._baselines:
            return
        # Rounded so float error does not build up over the years.
        self._total = round(total, 6)
        self._attr_native_value = self._total

    @property
    def available(self) -> bool:
        """Available once there is a total."""
        return self._attr_native_value is not None

