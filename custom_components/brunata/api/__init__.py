"""Client for the Brunata Online API.

The rest of the integration imports from here, not from the modules below.

    const      Addresses, headers, fixed values.
    errors     The error types.
    models     BrunataMeter and the parse records.
    http       Sending a request and reading the response.
    parse      Payloads to objects. No network.
    auth       BrunataAuth: the Keycloak login and the tokens.
    client     BrunataApiClient: fetching Brunata's data.
"""

from __future__ import annotations

from .client import BrunataApiClient
from .const import BASE_URL
from .errors import (
    BrunataApiError,
    BrunataAuthError,
    BrunataConnectionError,
    BrunataError,
    redact_email,
)
from .models import BrunataMeter, ParseReport, log_label, shared_names
from .parse import format_date, parse_reading_date, parse_timestamp

__all__ = [
    "BASE_URL",
    "BrunataApiClient",
    "BrunataApiError",
    "BrunataAuthError",
    "BrunataConnectionError",
    "BrunataError",
    "BrunataMeter",
    "ParseReport",
    "format_date",
    "log_label",
    "parse_reading_date",
    "parse_timestamp",
    "redact_email",
    "shared_names",
]
