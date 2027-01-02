"""The combined consumption of an account's heat cost allocators."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import BrunataDataUpdateCoordinator
from .api import BASE_URL
from .const import ALLOCATOR_TOTAL_DEVICE_SUFFIX, DOMAIN

_LOGGER = logging.getLogger(__name__)


class AllocatorReadings:
    """The accepted readings of an account's heat cost allocators.

    Written by each allocator's consumption sensor, read by the total sensor.
    """

    def __init__(self) -> None:
        """Initialize."""
        self.values: dict[str, float] = {}
        self.units: dict[str, str] = {}
        # Meters whose newest value corrects one that was too high.
        self.corrected: set[str] = set()
        self._listener: Callable[[], None] | None = None

    @callback
    def report(
        self, meter_id: str, value: float, unit: str, *, correction: bool = False
    ) -> None:
        """Record a meter's accepted value and tell the total sensor."""
        if self.values.get(meter_id) == value and self.units.get(meter_id) == unit:
            return
        self.values[meter_id] = value
        self.units[meter_id] = unit
        if correction:
            self.corrected.add(meter_id)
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


class BrunataAllocatorTotalSensor(
    CoordinatorEntity[BrunataDataUpdateCoordinator], RestoreEntity, SensorEntity
):
    """The combined consumption of all heat cost allocators on the account.

    Counts what the allocators' own sensors accept: an increase adds the
    difference, and a fall (an annual reset or a replaced meter, both already
    accepted by that sensor) adds the new value. A reset that the allocators
    report at different times can therefore not be counted twice in the
    statistics. The total only falls when an allocator corrects a reading that
    was too high, and Home Assistant then subtracts the difference, because the
    state class is TOTAL without last_reset.

    Starts at 0 when it is first created; a meter's first reading is only its
    baseline.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "allocator_total"
    _attr_state_class = SensorStateClass.TOTAL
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

    def _log_name(self, meter_id: str) -> str:
        """Return the meter's name for the log, or its id if it is gone."""
        meter = (self.coordinator.data or {}).get(meter_id)
        return meter.log_name if meter is not None else meter_id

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
                        "%s reports in %r, not %r like the other heat cost "
                        "allocators; it is left out of the total",
                        self._log_name(meter_id),
                        unit,
                        self._unit,
                    )
                continue
            # A meter's first reading is only its baseline.
            baseline = self._baselines.get(meter_id)
            corrected = meter_id in self._readings.corrected
            self._readings.corrected.discard(meter_id)
            if baseline is not None and (value > baseline or corrected):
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
