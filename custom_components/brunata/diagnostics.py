"""Diagnostics for the Brunata integration.

Email, password and meter number are redacted. Tokens are reported as present
or absent, never quoted.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant

from . import BrunataConfigEntry
from .api import BrunataApiError, BrunataMeter, format_date
from .sensor import disabled_allocator_ids

TO_REDACT = {CONF_EMAIL, CONF_PASSWORD}

# Identifies a physical device at an address. Redacted, not dropped, so the
# report shows whether Brunata sent one.
TO_REDACT_METER = {"meter_no"}


def _meter_diagnostics(meter: BrunataMeter) -> dict[str, Any]:
    """Describe one meter, redacted."""
    return async_redact_data(
        {key: format_date(value) for key, value in asdict(meter).items()},
        TO_REDACT_METER,
    )


def _api_status(err: BaseException | None) -> int | None:
    """Find the HTTP status behind a coordinator failure.

    last_exception is UpdateFailed; our error is somewhere in its __cause__
    chain. The seen-set guards against a cycle.
    """
    seen: set[int] = set()
    while err is not None and id(err) not in seen:
        if isinstance(err, BrunataApiError):
            return err.status
        seen.add(id(err))
        err = err.__cause__
    return None


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: BrunataConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry, loaded or not."""
    entry_report = {
        "version": entry.version,
        "data": async_redact_data(dict(entry.data), TO_REDACT),
    }

    coordinator = getattr(entry, "runtime_data", None)
    if coordinator is None:
        return {
            "entry": entry_report,
            "loaded": False,
        }

    client = coordinator.client
    meters = coordinator.data or {}

    return {
        "entry": entry_report,
        "loaded": True,
        "coordinator": {
            "last_update_success": coordinator.last_update_success,
            "last_exception": (
                repr(coordinator.last_exception)
                if coordinator.last_exception is not None
                else None
            ),
            "last_exception_status": _api_status(coordinator.last_exception),
            # An outage (no connection, or a 5xx) keeps the old values and
            # leaves last_update_success True, so it only shows here.
            "last_success": format_date(coordinator.last_success),
            "consecutive_connection_failures": coordinator.consecutive_failures,
            "last_connection_error": coordinator.last_connection_error,
            "rate_limited_until": format_date(coordinator.rate_limited_until),
            "login_retry_at": format_date(coordinator.login_retry_at),
            "meter_count": len(meters),
            # Entries before filtering. Zero means Brunata returned nothing.
            "raw_item_count": coordinator.last_parse.raw_item_count,
            # Still reported, but absent from "meters": their sensors keep the
            # last value.
            "unresolved_unit_meter_ids": sorted(
                coordinator.last_parse.unresolved_unit_meter_ids
            ),
            # Left out of the total, because their sensors are disabled.
            "disabled_allocator_ids": disabled_allocator_ids(hass, meters),
        },
        "api": client.diagnostics(),
        "meters": [_meter_diagnostics(meter) for meter in meters.values()],
    }
