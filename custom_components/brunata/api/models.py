"""The objects the API package hands to the rest of the integration."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import NamedTuple


def meter_name(meter_type: str, placement: str | None, meter_id: str) -> str:
    """Name a meter after its placement, or its id if it has none."""
    if placement:
        return f"{meter_type} - {placement}"
    return f"{meter_type} ({meter_id})"


def shared_names(names: Mapping[str, str]) -> set[str]:
    """Return the names, given by meter id, that more than one meter has."""
    return {name for name, count in Counter(names.values()).items() if count > 1}


def log_label(name: str, meter_id: str, *, shared: bool) -> str:
    """Return a meter's name for the log, on one line.

    The id is added only if another meter has the same name.
    """
    label = " ".join(name.split())
    return f"{label} ({meter_id})" if shared else label


@dataclass(frozen=True, slots=True)
class BrunataMeter:
    """A single meter and its most recent reading."""

    meter_id: str
    meter_no: str | None
    # Resolved name, e.g. "Radiator". Used for display only; decisions use
    # meter_type_code.
    meter_type: str
    # Resolved unit name, never a raw code: a meter whose unit cannot be
    # resolved is skipped by _parse_meters().
    unit: str
    # The raw meterType, already checked against SUPPORTED_METER_TYPES.
    meter_type_code: int | None = None
    value: float | None = None
    # The day of the reading. All reset rules in sensor.py compare on this.
    reading_date: date | None = None
    # The full latestReadingDate with time and offset, for the timestamp
    # sensor. None if Brunata sent no offset.
    reading_time: datetime | None = None
    # The customer's own label in Brunata Online, e.g. "Cold water". Free text;
    # _parse_meters() removes an email address from it.
    placement: str | None = None
    mounting_date: datetime | None = None
    # Brunata's stated precision. Wrong for heat cost allocators (0, while the
    # readings carry one decimal); sensor.py handles that.
    decimals: int | None = None
    transmitting: bool | None = None
    # Brunata's meter group, e.g. "O" for heating, "K"/"W" for cold/hot water.
    # Needed by async_get_daily_consumption().
    allocation_unit: str | None = None
    # Another meter on the account has the same name.
    name_is_shared: bool = False

    @property
    def name(self) -> str:
        """The name of the meter's device."""
        return meter_name(self.meter_type, self.placement, self.meter_id)

    @property
    def log_name(self) -> str:
        """The name used for the meter in the log."""
        return log_label(self.name, self.meter_id, shared=self.name_is_shared)


class ParseReport(NamedTuple):
    """What the last parse saw, beyond the meters it produced.

    A meter missing from the result is not necessarily gone: its unit may just
    not have resolved this poll, or Brunata may have returned nothing at all.
    """

    # Skipped because the unit did not resolve, but still reported by Brunata.
    unresolved_unit_meter_ids: frozenset[str]
    # Entries in the payload before filtering. Zero means Brunata reported
    # nothing, which says nothing about any single meter.
    raw_item_count: int


class ParsedMeters(NamedTuple):
    """What _parse_meters() returns."""

    meters: dict[str, BrunataMeter]
    report: ParseReport
