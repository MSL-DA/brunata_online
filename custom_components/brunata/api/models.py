"""The objects the API package hands to the rest of the integration."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import NamedTuple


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
    # The customer's own label in Brunata Online, e.g. "Koldt vand".
    placement: str | None = None
    mounting_date: datetime | None = None
    # Brunata's stated precision. Wrong for heat cost allocators (0, while the
    # readings carry one decimal); sensor.py handles that.
    decimals: int | None = None
    transmitting: bool | None = None
    # Brunata's meter group, e.g. "O" for heating, "K"/"W" for cold/hot water.
    # Needed by async_get_daily_consumption().
    allocation_unit: str | None = None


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
