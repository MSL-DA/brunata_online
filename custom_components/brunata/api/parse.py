"""Turning Brunata's payloads into the objects in models.py. No network."""

from __future__ import annotations

import logging
import math
from datetime import date, datetime
from functools import lru_cache
from typing import Any

from .const import ISSUE_TRACKER_URL, SUPPORTED_METER_TYPES, UNDEFINED_UNIT
from .errors import BrunataApiError, redact_email
from .models import (
    BrunataMeter,
    ParsedMeters,
    ParseReport,
    log_label,
    meter_name,
    shared_names,
)

_LOGGER = logging.getLogger(__name__)


@lru_cache(maxsize=64)
def _log_unresolved_unit(meter_id: str, name: str, code: str) -> None:
    """Log a meter skipped for an unresolvable unit, once per process.

    `meter_id` only keeps meters with the same name on two accounts apart.
    """
    _LOGGER.warning(
        "%s reports unit code %s, which cannot be resolved to a unit, so "
        "this meter is skipped for now. Its sensor stops updating and keeps "
        "the history it already has; it comes back on its own as soon as the "
        "unit resolves again. Creating it with the raw code as its unit would "
        "make Home Assistant treat it as a different measurement and discard "
        "that history, which cannot be undone. If this persists, please report "
        "it with this line at %s.",
        name,
        code,
        ISSUE_TRACKER_URL,
    )


def _meter_type_code(raw: Any) -> int | None:
    """Return meterType as an int, or None. Accepts a numeric string; not a bool."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        try:
            return int(raw.strip())
        except ValueError:
            return None
    return None


@lru_cache(maxsize=64)
def _log_unsupported_meter(meter_id: str, name: str, code: str) -> None:
    """Log a meter skipped for an unsupported type, once per process.

    `meter_id` only keeps meters with the same name on two accounts apart.
    `code` is a repr() from the caller, because lru_cache cannot hash a dict
    or list.
    """
    _LOGGER.warning(
        "%s has meterType %s, which this integration does not support, "
        "so no entity is created for it. Supported types are %s. If this "
        "meter measures consumption you expected to see in Home Assistant, "
        "please report it at %s with this line and what the meter physically "
        "measures — the log can give the code, but only you can say what the "
        "box on the wall is.",
        name,
        code,
        sorted(SUPPORTED_METER_TYPES),
        ISSUE_TRACKER_URL,
    )


def _as_text(raw: Any) -> str:
    """Return a lookup code as text; None becomes "" rather than "None"."""
    if raw is None:
        return ""
    return str(raw)


@lru_cache(maxsize=64)
def _warn_unresolved_code(what: str, code: str, table_size: int) -> None:
    """Warn about an unresolved lookup code, once per process."""
    _LOGGER.warning(
        "Brunata Online %s code %r does not resolve in the lookup table (%s entries).",
        what,
        code,
        table_size,
    )


def _table_entry(table: list[str], raw: Any) -> str | None:
    """Return a code's entry in a lookup table, or None. Logs nothing."""
    try:
        index = int(_as_text(raw))
        # Without this, -1 would silently return the last entry.
        if index < 0:
            raise IndexError(index)
        name = table[index]
    except (ValueError, IndexError):
        name = None

    # The tables contain empty slots, which count as unresolved.
    if not isinstance(name, str) or not name.strip():
        return None

    # Some entries carry a trailing space.
    return name.strip()


def _resolve(table: list[str], raw: Any, what: str) -> str | None:
    """Resolve a numeric code, or warn about it and return None."""
    name = _table_entry(table, raw)
    code = _as_text(raw)
    if name is None and code:
        _warn_unresolved_code(what, code, len(table))
    return name


def _lookup(table: list[str], raw: Any, what: str) -> str:
    """Resolve a code, falling back to the raw code.

    For the meter type only, which is cosmetic. The unit gets no fallback,
    because a wrong unit costs the meter its statistics.
    """
    return _resolve(table, raw, what) or _as_text(raw)


def parse_timestamp(raw: Any) -> datetime | None:
    """Parse a Brunata ISO timestamp, or return None if it cannot be read."""
    if isinstance(raw, str):
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            _LOGGER.debug("Could not parse timestamp %r", raw)
    return None


def _aware_or_none(value: datetime | None) -> datetime | None:
    """Return the timestamp only if it has a time zone; a timestamp sensor needs one."""
    if value is None or value.tzinfo is None:
        return None
    return value


def _parse_value(raw: Any) -> float | None:
    """Parse a reading, or return None for anything that is not a finite number.

    Bools are refused, since float(True) is 1.0.
    """
    if raw is None:
        return None
    if isinstance(raw, bool):
        _LOGGER.debug("Could not parse reading value %r", raw)
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        _LOGGER.debug("Could not parse reading value %r", raw)
        return None
    if not math.isfinite(value):
        _LOGGER.debug("Ignoring non-finite reading value %r", raw)
        return None
    return value


def parse_reading_date(raw: Any) -> date | None:
    """Parse the date part of a Brunata reading date, or return None."""
    if isinstance(raw, str):
        try:
            return date.fromisoformat(raw[:10])
        except ValueError:
            _LOGGER.debug("Could not parse reading date %r", raw)
    return None


def format_date(value: Any) -> Any:
    """Render a date or datetime as an ISO string; pass anything else through."""
    if isinstance(value, date):
        return value.isoformat()
    return value


def _parse_daily_consumption(
    payload: Any, meter_id: str, start: datetime, end: datetime
) -> list[float | None] | None:
    """Pick one meter's daily figures out of a /consumer/consumption payload.

        {"consumptionLines": [
            {"meter": {"meterId": 4711, ...},
             "consumptionValues": [
                 {"fromDate": "2026-01-01T00:00:00+01:00",
                  "toDate": "2026-01-02T00:00:00+01:00",
                  "consumption": 7},
                 ...]},
            ...]}

    Days are filtered by fromDate, because Brunata has returned one day more
    than asked for. An unusable payload raises BrunataApiError; a payload
    without the meter returns None.
    """
    if not isinstance(payload, dict):
        raise BrunataApiError(
            f"Expected a consumption object, got {type(payload).__name__}"
        )
    lines = payload.get("consumptionLines")
    if not isinstance(lines, list):
        raise BrunataApiError("Brunata Online consumption payload carried no consumptionLines")

    for line in lines:
        if not isinstance(line, dict):
            continue
        meter = line.get("meter")
        if not isinstance(meter, dict) or str(meter.get("meterId")) != meter_id:
            continue

        values = line.get("consumptionValues")
        if not isinstance(values, list):
            return None

        days: list[float | None] = []
        for value in values:
            if not isinstance(value, dict):
                continue
            from_date = parse_timestamp(value.get("fromDate"))
            if from_date is not None and from_date.tzinfo is None:
                # Not skipped: the skipped day could be the negative one that
                # rejects a fall.
                raise BrunataApiError(
                    f"Brunata Online consumption day without a time zone: {value.get('fromDate')!r}"
                )
            if from_date is None or not start <= from_date < end:
                continue
            days.append(_parse_value(value.get("consumption")))
        return days

    return None


def _placement(item: dict[str, Any]) -> str | None:
    """Return the customer's label for a meter, or None.

    An email address is removed here, because the label ends up in the device
    name, which Home Assistant can log as well.
    """
    raw = item.get("placement")
    return redact_email(raw) if isinstance(raw, str) and raw else None


def _names_by_id(payload: list[Any], meter_types: list[str]) -> dict[str, str]:
    """Name every meter in the payload, also those that will be skipped.

    A dismounted meter often has the same placement as the one that replaced it.
    """
    names: dict[str, str] = {}
    for item in payload:
        if not isinstance(item, dict) or item.get("meterId") is None:
            continue
        meter_id = str(item["meterId"])
        raw_type = item.get("meterType")
        meter_type = _table_entry(meter_types, raw_type) or _as_text(raw_type) or "Meter"
        names[meter_id] = meter_name(meter_type, _placement(item), meter_id)
    return names


def _parse_meters(
    payload: Any,
    *,
    meter_types: list[str] | None = None,
    measurement_units: list[str] | None = None,
) -> ParsedMeters:
    """Turn a /consumer/metersforconsumer payload into meters keyed by ID."""
    if not isinstance(payload, list):
        raise BrunataApiError(
            f"Expected a list of meters, got {type(payload).__name__}"
        )

    _LOGGER.debug("Brunata Online returned %s raw item(s)", len(payload))

    names = _names_by_id(payload, meter_types or [])
    shared = shared_names(names)
    meters: dict[str, BrunataMeter] = {}
    unresolved_units: set[str] = set()
    for index, item in enumerate(payload):
        if not isinstance(item, dict):
            _LOGGER.debug(
                "Item %s skipped: not an object (%s)", index, type(item).__name__
            )
            continue

        raw_id = item.get("meterId")
        if raw_id is None:
            _LOGGER.debug("Item %s skipped: meterId is null", index)
            continue

        meter_id = str(raw_id)
        name_is_shared = names[meter_id] in shared
        log_name = log_label(names[meter_id], meter_id, shared=name_is_shared)

        # Checked before the type, so a dismounted meter of an unsupported type
        # is not logged as one to report.
        dismounted = parse_timestamp(item.get("dismountedDate"))
        if dismounted is not None:
            _LOGGER.debug(
                "Item %s (%s) skipped: dismounted on %s",
                index,
                log_name,
                dismounted.date(),
            )
            continue

        type_code = _meter_type_code(item.get("meterType"))
        if type_code not in SUPPORTED_METER_TYPES:
            _log_unsupported_meter(meter_id, log_name, repr(item.get("meterType")))
            continue

        # A meter whose unit cannot be named is skipped, not given a raw code:
        # a changed unit makes Home Assistant drop the sensor's statistics.
        unit = _resolve(
            measurement_units or [], item.get("unit"), "measurement unit"
        )
        if unit is None or unit.lower() == UNDEFINED_UNIT:
            _log_unresolved_unit(meter_id, log_name, repr(item.get("unit")))
            # Still reported by Brunata: the sensor stays available and the
            # device cannot be deleted.
            unresolved_units.add(meter_id)
            continue

        value = _parse_value(item.get("latestReadingValue"))
        decimals = item.get("decimals")
        transmitting = item.get("transmitting")
        allocation_unit = item.get("allocationUnit")

        # Value and timestamp are logged so two polls show whether Brunata
        # sent anything new.
        _LOGGER.debug(
            "Item %s: %s meterType=%r unit=%r decimals=%r "
            "transmitting=%r value=%r latestReadingDate=%r",
            index,
            log_name,
            item.get("meterType"),
            item.get("unit"),
            decimals,
            transmitting,
            value,
            item.get("latestReadingDate"),
        )

        meters[meter_id] = BrunataMeter(
            meter_id=meter_id,
            meter_no=item.get("meterNo"),
            meter_type=_lookup(meter_types or [], item.get("meterType"), "meter type"),
            meter_type_code=type_code,
            unit=unit,
            value=value,
            reading_date=parse_reading_date(item.get("latestReadingDate")),
            reading_time=_aware_or_none(
                parse_timestamp(item.get("latestReadingDate"))
            ),
            placement=_placement(item),
            mounting_date=parse_timestamp(item.get("mountingDate")),
            # A non-negative int, not a bool. Otherwise sensor.py picks a
            # precision from the unit.
            decimals=(
                decimals
                if isinstance(decimals, int)
                and not isinstance(decimals, bool)
                and decimals >= 0
                else None
            ),
            transmitting=transmitting if isinstance(transmitting, bool) else None,
            allocation_unit=(
                allocation_unit.strip()
                if isinstance(allocation_unit, str) and allocation_unit.strip()
                else None
            ),
            name_is_shared=name_is_shared,
        )

    _LOGGER.debug("Parsed %s meters from Brunata Online", len(meters))
    return ParsedMeters(
        meters, ParseReport(frozenset(unresolved_units), len(payload))
    )
