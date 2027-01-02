"""Tests for the API layer's response handling."""

from datetime import date, datetime, timedelta, timezone

import asyncio
import itertools
import logging
import re
import time

import httpx
import pytest

from custom_components.brunata.api import (
    BrunataApiClient,
    BrunataApiError,
    BrunataAuthError,
    BrunataConnectionError,
)
from custom_components.brunata.api.const import (
    API_URL,
    DEFAULT_HEADERS,
    REFERER_URL,
    SUPPORTED_METER_TYPES,
)
from custom_components.brunata.api.http import _payload, async_request
from custom_components.brunata.api.parse import _parse_daily_consumption, _parse_meters


def _mark_logged_in(client, *, token="T", token_type="Bearer"):
    """Give the client a token good for the next five minutes."""
    client._auth._access_token = token
    client._auth._token_type = token_type
    client._auth._expires_at = time.time() + 300


class FakeResponse:
    def __init__(self, status_code=200, *, json_data=None, raises=None, headers=None):
        self.status_code = status_code
        self.headers = headers or {}
        self._json_data = json_data
        self._raises = raises

    def json(self):
        if self._raises is not None:
            raise self._raises
        return self._json_data


# Brunata's two lookup tables, copied in full from a live account's debug log
# (3 September 2026), empty slots and trailing spaces included. Do not invent
# entries here.
METER_TYPES = [
    "Collector",             # 0
    "Radiator",              # 1  heat cost allocator
    "Water",                 # 2
    "Temperature",           # 3
    "Gas",                   # 4
    "Electricity ",          # 5  trailing space is Brunata's, not a typo
    "Energy",                # 6
    "Humidity",              # 7
    "Fictive",               # 8
    "Hour counter",          # 9
    "Oxygen",                # 10
    "Meter visualization",   # 11
    "Smoke detector",        # 12
    "Leakage detector",      # 13
    "Climate sensor",        # 14
    "Carbon dioxide ",       # 15 trailing space is Brunata's
    "Acceleration Sensor",   # 16
    "Vibration Sensor",      # 17
    "Pressure sensor",       # 18
    "Smart Sensors",         # 19
    None,                    # 20
    None,                    # 21
    None,                    # 22
    None,                    # 23
    None,                    # 24
    None,                    # 25
    None,                    # 26
    "RME95",                 # 27
]

# Index -> name. 8 is m³ (water), 1 is units (heat cost allocators). kWh and
# units appear twice in Brunata's table.
_MEASUREMENT_UNIT_NAMES = {
    0: "undefined", 1: "units", 2: "Wh", 3: "MWh", 4: "GJ", 5: "GCal",
    6: "Btu", 7: "kWh", 8: "m³", 9: "liter", 10: "°C", 11: "hours",
    12: "units", 13: "m³ per hour", 14: "RH %", 15: "J", 16: "kWh",
    17: "day", 18: "Dal", 19: "MJ", 20: "kJ",
    # 21-50 reserved
    51: "EM units", 52: "RME82 units", 53: "RMK units",
    # 54-55 reserved
    56: "CLK units", 57: "VVM units", 58: "Clorius units",
    # 59-60 reserved
    61: "Doprimo units", 62: "RME80 units", 63: "Clorius C9 units",
    64: "K&L units", 65: "Kundo units", 66: "L&S units", 67: "Zenner units",
    68: "Minometer units", 69: "VVME80 units", 70: "VVM88 units",
    71: "VVME87 units", 72: "Geysir units", 73: "W", 74: "dismounts",
    75: "functionality test", 76: "Kcal", 77: "Mcal", 78: "state", 79: "ppm",
    80: "m³/s", 81: "m³/min", 82: "lx", 83: "counts", 84: "%", 85: "hPa",
    86: "level", 87: "Hz", 88: "g", 89: "m/s²", 90: "m²", 91: "‰",
    92: "shares", 93: "kPa", 94: "m", 95: "µS/cm",
}
MEASUREMENT_UNITS = [_MEASUREMENT_UNIT_NAMES.get(i) for i in range(96)]


def _parse(payload):
    """The meters half of a parse. _report() below is the other half."""
    return _parse_meters(
        payload, meter_types=METER_TYPES, measurement_units=MEASUREMENT_UNITS
    ).meters


def _report(payload):
    """The ParseReport half — what the parse saw beyond the meters."""
    return _parse_meters(
        payload, meter_types=METER_TYPES, measurement_units=MEASUREMENT_UNITS
    ).report


def _meter_item(meter_id="12345", *, dismounted=None, reading=True, value=42.0):
    """One entry shaped like the real /consumer/metersforconsumer payload."""
    return {
        "meterId": int(meter_id) if str(meter_id).isdigit() else meter_id,
        "placement": "Cold water",
        "meterNo": f"M{meter_id}",
        "meterType": 2,
        "mountingDate": "2018-10-23T14:10:40+02:00",
        "dismountedDate": dismounted,
        "allocationUnit": "K",
        "unit": "8",
        "printedSerialNo": None,
        "decimals": 3,
        "latestReadingDate": "2026-08-23T08:53:00+02:00" if reading else None,
        "latestReadingValue": value if reading else None,
        "transmitting": True,
    }


@pytest.mark.parametrize(
    ("status", "match"),
    [(429, "rate limit"), (503, "server error"), (404, "not found")],
)
def test_error_statuses_raise_api_error(status, match):
    """None of these are auth problems, so none of them may prompt the user for
    credentials."""
    with pytest.raises(BrunataApiError, match=match) as err:
        _payload(FakeResponse(status))
    assert err.value.status == status


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"Retry-After": "120"}, 120.0),
        ({"Retry-After": " 90 "}, 90.0),
        ({}, None),
        # The HTTP-date form is not read.
        ({"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}, None),
        ({"Retry-After": "0"}, None),
        ({"Retry-After": "-5"}, None),
        # float() accepts these; they would overflow timedelta.
        ({"Retry-After": "inf"}, None),
        ({"Retry-After": "Infinity"}, None),
        ({"Retry-After": "1e400"}, None),
        ({"Retry-After": "nan"}, None),
        # Enormous but real. The parser passes it on; the coordinator caps it.
        ({"Retry-After": "1e12"}, 1e12),
    ],
)
def test_retry_after_is_read_from_a_rate_limit(headers, expected):
    """429 is the one status where retrying quickly is actively harmful, so
    what Brunata asks for has to survive the trip to the coordinator."""
    with pytest.raises(BrunataApiError) as err:
        _payload(FakeResponse(429, headers=headers))
    assert err.value.status == 429
    assert err.value.retry_after == expected


def test_only_a_rate_limit_carries_a_retry_after():
    """A 503 is Brunata having a bad day, not a request to stay away."""
    with pytest.raises(BrunataApiError) as err:
        _payload(FakeResponse(503, headers={"Retry-After": "3600"}))
    assert err.value.retry_after is None


def test_unparseable_json_raises_api_error():
    with pytest.raises(BrunataApiError, match="invalid JSON"):
        _payload(FakeResponse(200, raises=ValueError("nope")))


def test_auth_error_in_body_is_an_auth_error():
    """Brunata reports some auth failures with HTTP 200 and an error body
    instead of a proper 401."""
    with pytest.raises(BrunataAuthError):
        _payload(
            FakeResponse(
                200,
                json_data={
                    "errorCode": "WB_WEBSERVICES_0011",
                    "errorMessage": "Not authorized",
                },
            )
        )


def test_other_error_in_body_is_not_an_auth_error():
    """A non-auth error body must not send the user off re-entering a password
    that was never wrong."""
    with pytest.raises(BrunataApiError, match="WB_SOMETHING_ELSE"):
        _payload(
            FakeResponse(
                200,
                json_data={"errorCode": "WB_SOMETHING_ELSE", "errorMessage": "Boom"},
            )
        )


def test_successful_payload_is_returned_untouched():
    payload = [_meter_item()]
    assert _payload(FakeResponse(200, json_data=payload)) is payload


def test_parses_meter_and_reading():
    meters = _parse([_meter_item("abc", value=13.5)])

    assert set(meters) == {"abc"}
    meter = meters["abc"]
    assert meter.meter_id == "abc"
    assert meter.meter_no == "Mabc"
    assert meter.meter_type == "Water"
    assert meter.unit == "m³"
    assert meter.value == 13.5
    assert meter.reading_date == date(2026, 8, 23)


def test_meter_without_a_reading_has_no_value():
    """A meter can exist before it has reported. It must still appear, so the
    entity is created and can pick up a value later."""
    meters = _parse([_meter_item("abc", reading=False)])

    assert meters["abc"].value is None
    assert meters["abc"].reading_date is None


def test_dismounted_meters_are_skipped():
    """A meter Brunata has physically removed never reports again. Carrying it
    would leave a device in Home Assistant frozen on its final reading,
    indistinguishable from a working one."""
    meters = _parse(
        [
            _meter_item("111"),
            _meter_item("222", dismounted="2026-03-01T09:00:00+01:00"),
        ]
    )
    assert set(meters) == {"111"}


def test_meter_without_an_id_is_skipped():
    """Previously str(None) produced a meter keyed "None", and an entity with
    unique_id brunata_None_consumption."""
    item = _meter_item("x")
    item["meterId"] = None

    assert _parse([item]) == {}


def test_malformed_entries_are_skipped_not_fatal():
    """One bad row must not cost the user every other meter."""
    meters = _parse(
        ["not a dict", {}, _meter_item("good")]
    )
    assert set(meters) == {"good"}


@pytest.mark.parametrize("raw_value", ["12,5", "n/a", "", {}, []])
def test_unparseable_reading_value_costs_one_meter_not_all_of_them(raw_value):
    """A bare float() would raise straight out of _parse_meters(), past every
    error type errors.py defines, and reach DataUpdateCoordinator as an
    unexpected exception — so one bad row would cost every meter that update.
    Every other field in the payload already degrades to None; this one has to
    as well."""
    item = _meter_item("abc")
    item["latestReadingValue"] = raw_value

    meters = _parse([item, _meter_item("good")])

    assert set(meters) == {"abc", "good"}
    assert meters["abc"].value is None
    assert meters["good"].value == 42.0


@pytest.mark.parametrize(
    "raw_value", ["NaN", "nan", "Infinity", "inf", "-inf", "1e400", float("nan")]
)
def test_a_non_finite_reading_value_is_dropped(raw_value):
    """float() accepts every one of these, and none of them is a reading."""
    item = _meter_item("abc")
    item["latestReadingValue"] = raw_value

    meters = _parse([item, _meter_item("good")])

    assert set(meters) == {"abc", "good"}
    assert meters["abc"].value is None
    assert meters["good"].value == 42.0


@pytest.mark.parametrize("raw_value", [True, False])
def test_a_boolean_reading_value_is_dropped(raw_value):
    """bool is a subclass of int, so float(True) is 1.0 and float(False) is 0.0."""
    item = _meter_item("abc")
    item["latestReadingValue"] = raw_value

    meters = _parse([item, _meter_item("good")])

    assert set(meters) == {"abc", "good"}
    assert meters["abc"].value is None
    assert meters["good"].value == 42.0


def test_reading_value_as_a_numeric_string_is_accepted():
    """The unit field already arrives as a string in this payload where it was
    an integer in the old one, so a value doing the same is not far-fetched."""
    item = _meter_item("abc")
    item["latestReadingValue"] = "151.037"

    assert _parse([item])["abc"].value == 151.037


def test_unparseable_reading_date_leaves_the_value_intact():
    item = _meter_item("abc")
    item["latestReadingDate"] = "not-a-date"

    meter = _parse([item])["abc"]
    assert meter.value == 42.0
    assert meter.reading_date is None


def test_timestamp_reading_date_is_accepted():
    item = _meter_item("abc")
    item["latestReadingDate"] = "2026-01-01T04:00:00Z"

    assert _parse([item])["abc"].reading_date == date(2026, 1, 1)


@pytest.mark.parametrize(
    ("type_code", "unit_code", "expected_type", "expected_unit"),
    [(1, 1, "Radiator", "units"), (2, 8, "Water", "m³")],
)
def test_codes_are_resolved_through_the_lookup_tables(
    type_code, unit_code, expected_type, expected_unit
):
    """The payload carries indices, not names. Resolving them wrong is not
    cosmetic: the device is named after the type, and Home Assistant suppresses
    a sensor's long term statistics when its unit changes, so water meters
    silently stopped recording."""
    item = _meter_item("abc")
    item["meterType"] = type_code
    item["unit"] = unit_code

    meter = _parse([item])["abc"]
    assert meter.meter_type == expected_type
    assert meter.unit == expected_unit


def test_a_null_meter_type_entry_falls_back_to_the_raw_code():
    """Brunata's live tables contain null entries — 7 of 28 meter types and 34
    of 96 units are reserved slots. Returning the None would put it straight
    into BrunataMeter.meter_type, and the sensor platform would die on
    meter_type.lower(), taking every entity with it.
    """
    types = ["Collector", None, "Water"] + [None] * 25
    units = ["undefined", "units"] + [None] * 94

    item = _meter_item("abc")
    item["meterType"] = 1
    item["unit"] = 1

    meter = _parse_meters(
        [item], meter_types=types, measurement_units=units
    ).meters["abc"]
    assert meter.meter_type == "1"
    assert meter.meter_type_code == 1
    assert meter.unit == "units"


@pytest.mark.parametrize("code", [21, 99, -1, "-1", -99, 8.0, "eight", None, ""])
def test_a_meter_whose_unit_cannot_be_resolved_is_skipped(code):
    """The unit gets no fallback, and that asymmetry is the whole point."""
    units = ["undefined", "units"] + [None] * 94

    item = _meter_item("abc")
    item["unit"] = code

    assert _parse_meters(
        [item], meter_types=METER_TYPES, measurement_units=units
    ).meters == {}


def test_a_meter_brunata_calls_undefined_is_skipped():
    """Index 0 of the unit table is the literal string "undefined"."""
    item = _meter_item("abc")
    item["unit"] = 0

    assert _parse_meters(
        [item], meter_types=METER_TYPES, measurement_units=["undefined", "units"]
    ).meters == {}


def test_one_unusable_unit_does_not_cost_the_other_meters():
    """The skip drops one item, not the response — the same shape as the
    meterType allowlist."""
    good = _meter_item("good")
    bad = _meter_item("bad")
    bad["unit"] = 99

    assert sorted(_parse([bad, good])) == ["good"]


@pytest.mark.parametrize("code", [1, 2, 5, 6])
def test_supported_meter_types_are_parsed(code):
    """The four codes on the allowlist: 1 = heat cost allocator (radiator),
    2 = water, 5 = electricity, 6 = energy (heat meter). All four are read off
    Brunata's own meterType table rather than guessed, and each was added
    because a real meter of that type turned up — see SUPPORTED_METER_TYPES."""
    item = _meter_item("abc")
    item["meterType"] = code

    assert "abc" in _parse([item])


@pytest.mark.parametrize("code", [1, 2, 5, 6])
def test_the_numeric_meter_type_is_carried_alongside_its_name(code):
    """sensor.py decides the 1 January reset from this number."""
    item = _meter_item("abc")
    item["meterType"] = code

    assert _parse([item])["abc"].meter_type_code == code


def test_the_numeric_meter_type_survives_an_unresolvable_name():
    """The code is read off the payload, not out of the lookup table, so it is
    still there when the name falls back to the raw code.
    """
    item = _meter_item("abc")
    item["meterType"] = 1

    meter = _parse_meters(
        [item], meter_types=[], measurement_units=MEASUREMENT_UNITS
    ).meters["abc"]

    assert meter.meter_type == "1"
    assert meter.meter_type_code == 1


def test_a_meter_type_given_as_a_string_is_carried_as_an_int():
    """`unit` arrives as a string in this payload, so meterType could too. The
    code must be comparable to the ints in SUPPORTED_METER_TYPES and
    ANNUAL_RESET_METER_TYPES either way."""
    item = _meter_item("abc")
    item["meterType"] = "1"

    assert _parse([item])["abc"].meter_type_code == 1


def test_detectors_never_become_entities():
    """The whole reason SUPPORTED_METER_TYPES exists."""
    assert 12 not in SUPPORTED_METER_TYPES
    assert 13 not in SUPPORTED_METER_TYPES


def test_the_allowlist_is_what_the_table_says_it_is():
    """The numbers, written down once, next to what they mean."""
    assert SUPPORTED_METER_TYPES == frozenset({1, 2, 5, 6})
    assert METER_TYPES[1] == "Radiator"
    assert METER_TYPES[2] == "Water"
    # Brunata's entry has a trailing space.
    assert METER_TYPES[5] == "Electricity "
    assert METER_TYPES[6] == "Energy"

    electricity = _meter_item("abc")
    electricity["meterType"] = 5
    electricity["unit"] = 7
    meter = _parse([electricity])["abc"]
    assert meter.meter_type == "Electricity"
    assert meter.unit == "kWh"

    # GJ is one of the energy units in the table, picked for the check; which
    # unit a heat meter actually reports is not known from issue #93.
    heat = _meter_item("def")
    heat["meterType"] = 6
    heat["unit"] = 4
    meter = _parse([heat])["def"]
    assert meter.meter_type == "Energy"
    assert meter.meter_type_code == 6
    assert meter.unit == "GJ"


# 12 and 13: smoke and leak detectors. 3 and 4: temperature and gas. 27 is the
# last entry in the table; -1 and 99 are outside it.
@pytest.mark.parametrize("code", [0, 3, 4, 9, 12, 13, 17, 27, -1, 99])
def test_unsupported_meter_types_never_become_entities(code):
    """The safety boundary. Brunata's portal can carry leak and smoke
    detectors, and this integration polls once an hour over a cloud API — up
    to 59 minutes and 30 seconds can pass between an event and Home Assistant
    hearing about it.
    """
    item = _meter_item("abc")
    item["meterType"] = code

    assert _parse([item]) == {}


@pytest.mark.parametrize(
    "raw", [None, "", "abc", "1.5", {}, [], True, False, float("nan")]
)
def test_unusable_meter_type_fails_closed(raw):
    """A meterType that cannot be checked against the allowlist is treated as
    unsupported, not as supported. Failing open here would put exactly the
    meters we cannot identify into Home Assistant."""
    item = _meter_item("abc")
    item["meterType"] = raw

    assert _parse([item]) == {}


@pytest.mark.parametrize("raw", [{}, [], {"a": 1}, [1, 2]])
def test_unhashable_meter_type_does_not_take_down_the_parse(raw):
    """The skip is logged through an lru_cache, which hashes its arguments.
    Passing the raw meterType in raised TypeError out of _parse_meters() for
    a dict or a list — costing every meter that update, which is the exact
    failure the filter exists to prevent. The caller formats it first."""
    good = _meter_item("good")
    bad = _meter_item("bad")
    bad["meterType"] = raw

    assert sorted(_parse([bad, good])) == ["good"]


def test_meter_type_as_a_numeric_string_is_accepted():
    """`unit` arrives as a string in this payload where it was an integer in
    the old one, so meterType could do the same."""
    item = _meter_item("abc")
    item["meterType"] = "2"

    assert "abc" in _parse([item])


def test_a_supported_meter_survives_alongside_an_unsupported_one():
    """The filter drops one item, not the whole response."""
    water = _meter_item("water")
    water["meterType"] = 2
    detector = _meter_item("detector")
    detector["meterType"] = 13

    assert sorted(_parse([water, detector])) == ["water"]


def test_trailing_whitespace_in_table_entries_is_stripped():
    """The live table has entries with a trailing space; left unstripped it
    would end up in the device name verbatim."""
    item = _meter_item("abc")
    item["meterType"] = 1

    meter = _parse_meters(
        [item], meter_types=["", "Radiator "], measurement_units=MEASUREMENT_UNITS
    ).meters["abc"]
    assert meter.meter_type == "Radiator"


def test_a_negative_unit_code_does_not_wrap_round_the_table():
    """Python indexes lists from both ends. Brunata does not."""
    item = _meter_item("abc")
    item["unit"] = -1

    assert _parse_meters(
        [item],
        meter_types=METER_TYPES,
        measurement_units=["undefined", "units", "m3", "THE-LAST-ENTRY"],
    ).meters == {}


def test_an_unknown_meter_type_code_still_falls_back():
    """The meter type keeps its fallback, and this is the test that says so."""
    item = _meter_item("abc")
    item["meterType"] = 2

    meter = _parse_meters(
        [item], meter_types=["Collector", "Radiator"],
        measurement_units=MEASUREMENT_UNITS,
    ).meters["abc"]
    assert meter.meter_type == "2"
    assert meter.meter_type_code == 2
    # And the unit, which did resolve, is untouched by the type's trouble.
    assert meter.unit == "m³"


def test_without_lookup_tables_no_meter_is_created():
    """The locale resource failing to load is already an error the coordinator
    turns into a retry, so this path should not be reachable in production —
    but if it ever is, no meter may come out of it.
    """
    assert _parse_meters([_meter_item("abc")]).meters == {}


def test_a_skipped_meter_type_is_logged_once_per_run(caplog):
    """A skipped meter must not fill the log with the same line every hour."""
    item = _meter_item("logged-once-type")
    item["placement"] = "Hallway"
    item["meterType"] = 13

    with caplog.at_level(logging.WARNING, logger="custom_components.brunata.api.parse"):
        _parse([item])
        _parse([item])
        _parse([item])

    start = "Leakage detector - Hallway has"
    lines = [r for r in caplog.records if r.getMessage().startswith(start)]
    assert len(lines) == 1
    assert lines[0].levelno == logging.WARNING


def test_a_skipped_unit_is_logged_once_per_run(caplog):
    """The same rule for the other skip. See the test above."""
    item = _meter_item("logged-once-unit")
    item["placement"] = "Basement"
    item["unit"] = 99

    with caplog.at_level(logging.WARNING, logger="custom_components.brunata.api.parse"):
        _parse([item])
        _parse([item])
        _parse([item])

    lines = [r for r in caplog.records if r.getMessage().startswith("Water - Basement reports")]
    assert len(lines) == 1


def test_a_skipped_unit_is_reported_rather_than_silently_dropped():
    """The meter is skipped, but it is not gone, and the difference matters."""
    units = ["undefined", "units"] + [None] * 94

    bad = _meter_item("bad")
    bad["unit"] = 99
    good = _meter_item("good")
    # Index 8 is an empty slot in this table, so a resolvable unit is needed.
    good["unit"] = 1

    parsed = _parse_meters(
        [bad, good], meter_types=METER_TYPES, measurement_units=units
    )

    assert set(parsed.meters) == {"good"}
    assert parsed.report.unresolved_unit_meter_ids == frozenset({"bad"})


def test_an_unsupported_meter_type_is_not_reported_as_unresolved():
    """The two skips are not the same thing."""
    detector = _meter_item("detector")
    detector["meterType"] = 13

    assert _report([detector]).unresolved_unit_meter_ids == frozenset()


def test_a_dismounted_meter_is_not_reported_as_unresolved():
    """A dismounted meter really is gone, and must stay removable."""
    item = _meter_item("gone", dismounted="2026-03-01T09:00:00+01:00")

    assert _report([item]).unresolved_unit_meter_ids == frozenset()


@pytest.mark.parametrize(("payload", "expected"), [([], 0), ([_meter_item("a")], 1)])
def test_the_raw_item_count_is_what_brunata_sent(payload, expected):
    """Counted before any filtering."""
    assert _report(payload).raw_item_count == expected


def test_an_empty_payload_parses_to_a_successful_update_with_no_meters():
    """The premise behind async_remove_config_entry_device()'s raw count check."""
    parsed = _parse_meters([], meter_types=METER_TYPES, measurement_units=[""])

    assert parsed.meters == {}
    assert parsed.report.raw_item_count == 0


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("too slow"),
        httpx.RemoteProtocolError("garbled"),
        # Under RequestError but not TransportError.
        httpx.TooManyRedirects("redirect loop"),
        httpx.DecodingError("bad content-encoding"),
    ],
)
async def test_request_failures_become_a_connection_error(error):
    """Everything under httpx.RequestError means the same thing here."""

    class FakeHttp:
        async def request(self, method, url, **kwargs):
            raise error

    with pytest.raises(BrunataConnectionError):
        await async_request(FakeHttp(), "GET", "https://example.invalid")


async def test_a_url_we_built_wrong_is_not_disguised_as_a_network_problem():
    """httpx.InvalidURL sits outside RequestError, and that is why the handler
    is RequestError rather than HTTPError.
    """

    class FakeHttp:
        async def request(self, method, url, **kwargs):
            raise httpx.InvalidURL("not a url")

    with pytest.raises(httpx.InvalidURL):
        await async_request(FakeHttp(), "GET", "not a url")


async def test_the_browser_headers_reach_the_http_client(hass):
    """The headers are the whole defence against Brunata's bot protection."""
    client = await BrunataApiClient.async_create(hass, "user@example.com", "s3cret")
    try:
        for name, value in DEFAULT_HEADERS.items():
            assert client._client.headers[name] == value
    finally:
        await client.async_close()


def test_the_browser_version_is_the_same_in_all_four_places():
    """Bumping the Edge version means editing four strings, and missing one
    produces headers no real browser would send — which is worse than being a
    version behind, because it is exactly the inconsistency bot protection
    looks for.
    """
    user_agent = DEFAULT_HEADERS["User-Agent"]
    client_hints = DEFAULT_HEADERS["Sec-Ch-Ua"]

    versions = {
        re.search(r"Chrome/(\d+)", user_agent).group(1),
        re.search(r"Edg/(\d+)", user_agent).group(1),
        re.search(r'"Chromium";v="(\d+)"', client_hints).group(1),
        re.search(r'"Microsoft Edge";v="(\d+)"', client_hints).group(1),
    }

    assert len(versions) == 1, f"Edge version differs between the headers: {versions}"


def test_the_client_hints_match_what_chromium_sends_for_the_version():
    """Chromium derives the "Not A Brand" entry and the order from the major
    version, in components/embedder_support/user_agent_utils.cc."""
    version = int(re.search(r"Chrome/(\d+)", DEFAULT_HEADERS["User-Agent"]).group(1))
    chars = " (:-./);=?_"
    brands = (
        f'"Not{chars[version % 11]}A{chars[(version + 1) % 11]}Brand"'
        f';v="{("8", "99", "24")[version % 3]}"',
        f'"Chromium";v="{version}"',
        f'"Microsoft Edge";v="{version}"',
    )
    positions = list(itertools.permutations(range(3)))[version % 6]
    expected = [brand for _, brand in sorted(zip(positions, brands, strict=True))]

    assert DEFAULT_HEADERS["Sec-Ch-Ua"] == ", ".join(expected)


async def test_the_lookup_tables_are_loaded_before_the_meters_are_parsed():
    """Order, not just outcome."""
    calls: list[str] = []

    class FakeHttp:
        async def request(self, method, url, **kwargs):
            calls.append(url)
            if url.endswith("/locales/en/common"):
                return FakeResponse(
                    200,
                    json_data={
                        "mappers": {
                            "meterType": METER_TYPES,
                            "measurementUnit": MEASUREMENT_UNITS,
                        }
                    },
                )
            return FakeResponse(200, json_data=[_meter_item("abc")])

    client = BrunataApiClient("user@example.com", "s3cret", FakeHttp())
    _mark_logged_in(client)

    meters = await client.async_get_meters()

    assert calls[0].endswith("/locales/en/common")
    assert calls[1].endswith("/consumer/metersforconsumer")
    assert set(meters) == {"abc"}


async def test_the_parse_report_describes_the_call_it_came_from():
    """The coordinator reads the report immediately after the meters, and the
    two have to describe the same poll."""

    class FakeHttp:
        async def request(self, method, url, **kwargs):
            return FakeResponse(200, json_data=[_meter_item("abc")])

    client = BrunataApiClient("user@example.com", "s3cret", FakeHttp())
    _mark_logged_in(client)
    client._meter_types = METER_TYPES
    client._measurement_units = MEASUREMENT_UNITS
    client._lookup_tables_loaded = True

    # Before any call: nothing has been reported, so nothing may be concluded.
    assert client.last_parse_report().raw_item_count == 0

    await client.async_get_meters()

    assert client.last_parse_report().raw_item_count == 1
    assert client.last_parse_report().unresolved_unit_meter_ids == frozenset()


def test_non_list_payload_raises_api_error():
    with pytest.raises(BrunataApiError, match="Expected a list"):
        _parse({"unexpected": True})


# --- fields that only /consumer/metersforconsumer carries -----------------


def test_placement_is_read_from_the_payload():
    """The label the customer set in Brunata's own UI. It becomes the device
    name, so "Cold water" beats "Water (7822808)"."""
    assert _parse([_meter_item("abc")])["abc"].placement == "Cold water"


def test_an_email_address_in_the_placement_is_removed(caplog):
    """The placement is free text, and Home Assistant logs device names too."""
    item = _meter_item("abc")
    item["placement"] = "Kitchen private.person@example.com"

    with caplog.at_level(logging.DEBUG):
        meter = _parse([item])["abc"]

    assert meter.placement == "Kitchen **REDACTED**"
    assert "Item 0: Water - Kitchen **REDACTED** meterType=2" in caplog.text
    assert "private.person" not in caplog.text


def _item_lines(caplog, payload):
    """The log line of every item in a payload."""
    with caplog.at_level(logging.DEBUG, logger="custom_components.brunata.api.parse"):
        caplog.clear()
        _parse(payload)
    return [
        r.getMessage() for r in caplog.records if r.getMessage().startswith("Item ")
    ]


def test_an_item_is_logged_with_the_name_of_the_meter(caplog):
    (line,) = _item_lines(caplog, [_meter_item("4711")])
    assert line.startswith("Item 0: Water - Cold water meterType=2 unit='8' ")
    assert "4711" not in line


def test_an_item_without_a_placement_is_logged_with_type_and_id(caplog):
    item = _meter_item("4711")
    item["placement"] = None
    (line,) = _item_lines(caplog, [item])
    assert line.startswith("Item 0: Water (4711) meterType=2 ")


def test_meters_with_the_same_name_are_logged_with_their_id(caplog):
    """Also when one of them is skipped: a dismounted meter often has the same
    placement as the one that replaced it."""
    other = _meter_item("4713")
    other["placement"] = "Hot water"
    lines = _item_lines(
        caplog,
        [
            _meter_item("4711", dismounted="2026-10-21T00:00:00+02:00"),
            _meter_item("4712"),
            other,
        ],
    )
    assert lines[0] == (
        "Item 0 (Water - Cold water (4711)) skipped: dismounted on 2026-10-21"
    )
    assert lines[1].startswith("Item 1: Water - Cold water (4712) meterType=2 ")
    assert lines[2].startswith("Item 2: Water - Hot water meterType=2 ")


def test_a_placement_cannot_break_the_log_line(caplog):
    item = _meter_item("4711")
    item["placement"] = "Cold\n water "
    (line,) = _item_lines(caplog, [item])
    assert line.startswith("Item 0: Water - Cold water meterType=2 ")


@pytest.mark.parametrize("placement", [None, "", 42])
def test_unusable_placement_becomes_none(placement):
    item = _meter_item("abc")
    item["placement"] = placement

    assert _parse([item])["abc"].placement is None


def test_mounting_date_is_parsed_with_its_offset():
    """The replacement signal. It must survive as a comparable value, or a
    meter swap looks identical to a glitch."""
    meter = _parse([_meter_item("abc")])["abc"]

    assert meter.mounting_date is not None
    assert meter.mounting_date.year == 2018
    assert meter.mounting_date.utcoffset() is not None


def test_unparseable_mounting_date_is_not_fatal():
    item = _meter_item("abc")
    item["mountingDate"] = "whenever"

    assert _parse([item])["abc"].mounting_date is None


def test_decimals_and_transmitting_are_carried_through():
    """decimals is carried through as Brunata sends it. sensor.py uses it as
    the displayed precision for every meter except heat cost allocators, where
    Brunata's 0 does not match the one decimal in the reading."""
    meter = _parse([_meter_item("abc")])["abc"]

    assert meter.decimals == 3
    assert meter.transmitting is True


def test_the_reading_time_keeps_the_time_and_offset():
    """reading_date keeps only the day (issue #89). reading_time is the same
    field with nothing thrown away."""
    meter = _parse([_meter_item("abc")])["abc"]

    assert meter.reading_date == date(2026, 8, 23)
    assert meter.reading_time == datetime(
        2026, 8, 23, 8, 53, tzinfo=timezone(timedelta(hours=2))
    )


@pytest.mark.parametrize("raw", ["2026-08-23", "2026-08-23T08:53:00", "garbled", 5])
def test_a_reading_time_without_an_offset_is_dropped(raw):
    """Home Assistant raises on a timestamp sensor value without a time zone,
    so a time Brunata sent without one is not passed on. The day still is."""
    item = _meter_item("abc")
    item["latestReadingDate"] = raw

    assert _parse([item])["abc"].reading_time is None


@pytest.mark.parametrize(
    ("raw", "expected"), [("K", "K"), (" O ", "O"), ("", None), (None, None), (7, None)]
)
def test_allocation_unit_is_carried_through(raw, expected):
    """The consumption call selects meters by allocationUnit, so it has to
    survive the parse. Anything that is not a usable string is None, which
    sensor.py reads as "cannot ask"."""
    item = _meter_item("abc")
    item["allocationUnit"] = raw

    assert _parse([item])["abc"].allocation_unit == expected


# --- /consumer/consumption -------------------------------------------------

_CET = timezone(timedelta(hours=1))


def _consumption_payload():
    """Shaped like the live endpoint: every meter in the group, one line each,
    and one day more than was asked for."""

    def day(year, month, day_of_month, consumption):
        start = datetime(year, month, day_of_month, tzinfo=_CET)
        return {
            "fromDate": start.isoformat(),
            "toDate": (start + timedelta(days=1)).isoformat(),
            "consumption": consumption,
        }

    return {
        "startDate": "2025-12-31T00:00:00+01:00",
        "endDate": "2026-01-02T00:00:00+01:00",
        "interval": "D",
        "consumptionLines": [
            {"meter": {"meterId": 111}, "consumptionValues": [day(2025, 12, 31, 9)]},
            {
                "meter": {"meterId": 4711},
                "consumptionValues": [
                    day(2025, 12, 31, 6),
                    day(2026, 1, 1, 7),
                    day(2026, 1, 2, 6),
                    {"fromDate": "garbled", "consumption": 99},
                ],
            },
        ],
    }


def test_daily_consumption_is_picked_out_by_meter_and_period():
    days = _parse_daily_consumption(
        _consumption_payload(),
        "4711",
        datetime(2025, 12, 31, tzinfo=_CET),
        datetime(2026, 1, 2, tzinfo=_CET),
    )

    # The day starting at the end of the period, and the unreadable one, are
    # left out.
    assert days == [6.0, 7.0]


def test_daily_consumption_keeps_a_null_day_as_none():
    payload = _consumption_payload()
    payload["consumptionLines"][1]["consumptionValues"][0]["consumption"] = None

    days = _parse_daily_consumption(
        payload,
        "4711",
        datetime(2025, 12, 31, tzinfo=_CET),
        datetime(2026, 1, 2, tzinfo=_CET),
    )

    assert days == [None, 7.0]


def test_daily_consumption_for_a_meter_not_in_the_answer_is_none():
    assert (
        _parse_daily_consumption(
            _consumption_payload(),
            "999",
            datetime(2025, 12, 31, tzinfo=_CET),
            datetime(2026, 1, 2, tzinfo=_CET),
        )
        is None
    )


def test_a_consumption_day_without_a_time_zone_is_an_api_error():
    """Not skipped: a skipped day could be the negative one that rejects a fall."""
    payload = _consumption_payload()
    payload["consumptionLines"][1]["consumptionValues"][1]["fromDate"] = (
        "2026-01-01T00:00:00"
    )

    with pytest.raises(BrunataApiError):
        _parse_daily_consumption(
            payload,
            "4711",
            datetime(2025, 12, 31, tzinfo=_CET),
            datetime(2026, 1, 2, tzinfo=_CET),
        )


@pytest.mark.parametrize("payload", [[], {"consumptionLines": None}, "x"])
def test_an_unusable_consumption_payload_is_an_api_error(payload):
    with pytest.raises(BrunataApiError):
        _parse_daily_consumption(
            payload,
            "1",
            datetime(2025, 12, 31, tzinfo=_CET),
            datetime(2026, 1, 2, tzinfo=_CET),
        )


async def test_daily_consumption_is_requested_the_way_the_page_requests_it():
    """Parameters as Brunata's own consumption page sends them, read off the
    browser's network inspector."""
    calls = []

    class FakeHttp:
        async def request(self, method, url, **kwargs):
            calls.append((method, url, kwargs))
            return FakeResponse(200, json_data=_consumption_payload())

    client = BrunataApiClient("user@example.com", "s3cret", FakeHttp())

    async def _fake_login(*, force=False):
        _mark_logged_in(client)

    client._auth.async_ensure_token = _fake_login

    days = await client.async_get_daily_consumption(
        "4711",
        "O",
        datetime(2025, 12, 31, tzinfo=_CET),
        datetime(2026, 1, 2, tzinfo=_CET),
    )

    assert days == [6.0, 7.0]
    method, url, kwargs = calls[0]
    assert method == "GET"
    assert url == f"{API_URL}/consumer/consumption"
    assert kwargs["params"] == {
        "startdate": "2025-12-31T00:00:00.000+01:00",
        "enddate": "2026-01-02T00:00:00.000+01:00",
        "interval": "D",
        "allocationunit": "O",
    }


@pytest.mark.parametrize("decimals", [None, "3", 1.5, True, False])
def test_non_integer_decimals_is_ignored(decimals):
    """True and False are in this list because bool subclasses int."""
    item = _meter_item("abc")
    item["decimals"] = decimals

    assert _parse([item])["abc"].decimals is None


def test_a_negative_decimals_is_ignored():
    """There is no such thing as minus four decimal places."""
    item = _meter_item("abc")
    item["decimals"] = -4

    assert _parse([item])["abc"].decimals is None


async def test_meters_are_fetched_from_metersforconsumer():
    """The endpoint itself. /consumer/meters answers too, with a different
    shape and without placement, mountingDate or decimals — so a silent
    revert would parse to nothing rather than fail loudly."""
    calls: list[tuple[str, str, dict]] = []

    class FakeHttp:
        async def request(self, method, url, **kwargs):
            calls.append((method, url, kwargs.get("headers") or {}))
            return FakeResponse(200, json_data=[_meter_item("abc")])

    client = BrunataApiClient("user@example.com", "s3cret", FakeHttp())
    _mark_logged_in(client)
    client._meter_types = METER_TYPES
    client._measurement_units = MEASUREMENT_UNITS
    client._lookup_tables_loaded = True

    meters = await client.async_get_meters()

    assert set(meters) == {"abc"}
    method, url, headers = calls[0]
    assert method == "GET"
    assert url.endswith("/consumer/metersforconsumer")
    assert headers["Authorization"] == "Bearer T"
    assert headers["Referer"] == REFERER_URL


async def test_stale_token_on_the_locale_endpoint_retries_with_a_fresh_login():
    """The 401 retry used to live inside the meters call alone. A stale token
    on the locale resource therefore fell through to _payload(), surfaced as
    "invalid JSON", and — because the lookup tables are fetched once per
    client — repeated on every poll until something else happened to fix it."""
    responses = [
        FakeResponse(401, json_data=None),
        FakeResponse(200, json_data={"mappers": {"meterType": ["a"], "measurementUnit": ["b"]}}),
    ]
    logins: list[bool] = []

    class FakeHttp:
        async def request(self, method, url, **kwargs):
            return responses.pop(0)

    client = BrunataApiClient("user@example.com", "s3cret", FakeHttp())

    async def _fake_login(*, force=False):
        logins.append(force)
        _mark_logged_in(client)

    client._auth.async_ensure_token = _fake_login

    await client._async_ensure_lookup_tables()

    assert logins == [False, True]
    assert client._lookup_tables_loaded is True
    assert client._meter_types == ["a"]


@pytest.mark.parametrize("status", [401, 403])
async def test_a_rejected_token_is_retried_once_with_a_fresh_login(status):
    """A cached token can look locally valid while the server no longer accepts
    it — a revoked Keycloak session, or clock drift.
    """
    responses = [FakeResponse(status), FakeResponse(200, json_data=[])]
    logins: list[bool] = []

    class FakeHttp:
        async def request(self, method, url, **kwargs):
            return responses.pop(0)

    client = BrunataApiClient("user@example.com", "s3cret", FakeHttp())

    async def _fake_login(*, force=False):
        logins.append(force)
        _mark_logged_in(client)

    client._auth.async_ensure_token = _fake_login

    response = await client._async_authenticated_get(
        f"{API_URL}/consumer/metersforconsumer"
    )

    assert response.status_code == 200
    # The retry is a *forced* login: without it, async_ensure_token() would hand back
    # the same cached token the server has just refused.
    assert logins == [False, True]


@pytest.mark.parametrize("refused_again", [False, True])
async def test_a_token_refused_in_the_body_is_retried_with_a_fresh_login(refused_again):
    """Brunata can refuse a token with HTTP 200 and an error body."""
    refusal = {"errorCode": "WB_WEBSERVICES_0011", "errorMessage": "Not authorized"}
    responses = [
        FakeResponse(200, json_data=refusal),
        FakeResponse(200, json_data=refusal if refused_again else []),
    ]
    logins: list[bool] = []

    class FakeHttp:
        async def request(self, method, url, **kwargs):
            return responses.pop(0)

    client = BrunataApiClient("user@example.com", "s3cret", FakeHttp())
    client._lookup_tables_loaded = True

    async def _fake_login(*, force=False):
        logins.append(force)
        _mark_logged_in(client)

    client._auth.async_ensure_token = _fake_login

    if refused_again:
        with pytest.raises(BrunataAuthError):
            await client.async_get_meters()
    else:
        assert await client.async_get_meters() == {}

    assert logins == [False, True]


async def test_a_token_rejected_after_a_fresh_login_is_an_auth_error():
    """Only a 401 on the *second* attempt means the credentials are no longer
    accepted.
    """
    responses = [FakeResponse(401), FakeResponse(401)]
    logins: list[bool] = []

    class FakeHttp:
        async def request(self, method, url, **kwargs):
            return responses.pop(0)

    client = BrunataApiClient("user@example.com", "s3cret", FakeHttp())

    async def _fake_login(*, force=False):
        logins.append(force)
        _mark_logged_in(client)

    client._auth.async_ensure_token = _fake_login

    with pytest.raises(BrunataAuthError, match="even after a fresh login"):
        await client._async_authenticated_get(
            f"{API_URL}/consumer/metersforconsumer"
        )

    assert logins == [False, True]


async def test_a_403_after_a_fresh_login_is_not_an_auth_error():
    """The login has just succeeded, so the password is right."""
    responses = [FakeResponse(403), FakeResponse(403)]
    logins: list[bool] = []

    class FakeHttp:
        async def request(self, method, url, **kwargs):
            return responses.pop(0)

    client = BrunataApiClient("user@example.com", "s3cret", FakeHttp())

    async def _fake_login(*, force=False):
        logins.append(force)
        _mark_logged_in(client)

    client._auth.async_ensure_token = _fake_login

    with pytest.raises(BrunataApiError, match="not a wrong password") as caught:
        await client._async_authenticated_get(
            f"{API_URL}/consumer/metersforconsumer"
        )

    assert caught.value.status == 403
    assert logins == [False, True]


async def test_client_diagnostics_reports_tokens_without_quoting_them():
    """An access token is a working credential for as long as it lives, and a
    diagnostics file gets attached to public issues. The decision about what is
    safe to publish belongs next to the fields: the lookup tables on the
    client, and the two token keys on BrunataAuth, which owns the tokens."""
    client = BrunataApiClient("user@example.com", "s3cret", object())
    client._auth._access_token = "secret-access-token"
    client._auth._refresh_token = "secret-refresh-token"
    client._meter_types = ["Collector", "Radiator"]
    client._measurement_units = ["undefined", "units"]
    client._lookup_tables_loaded = True

    report = client.diagnostics()

    assert report["has_access_token"] is True
    assert report["has_refresh_token"] is True
    assert "secret-access-token" not in str(report)
    assert "secret-refresh-token" not in str(report)
    assert report["lookup_tables_loaded"] is True
    assert report["meter_types"] == ["Collector", "Radiator"]

    # Copied, not handed out: the caller must not be able to mutate the table
    # the parser resolves meter types against.
    report["meter_types"].append("Injected")
    assert client._meter_types == ["Collector", "Radiator"]


@pytest.mark.parametrize(
    "mappers",
    [
        {},
        {"meterType": [], "measurementUnit": ["units"]},
        {"meterType": ["Collector", "Radiator"], "measurementUnit": []},
        {"meterType": [], "measurementUnit": []},
        {"meterType": None, "measurementUnit": None},
    ],
)
async def test_empty_lookup_tables_fail_the_update_instead_of_creating_wrong_units(
    mappers,
):
    """An empty table is as unusable as a missing one, and continuing costs
    more than failing.
    """

    class FakeHttp:
        async def request(self, method, url, **kwargs):
            return FakeResponse(200, json_data={"mappers": mappers})

    client = BrunataApiClient("user@example.com", "s3cret", FakeHttp())
    _mark_logged_in(client)

    with pytest.raises(BrunataApiError, match="cannot be resolved"):
        await client._async_ensure_lookup_tables()

    # Not marked as loaded, so the next poll tries again.
    assert client._lookup_tables_loaded is False
    assert client._meter_types == []
    assert client._measurement_units == []


@pytest.mark.parametrize("payload", [[], "text", None])
async def test_unexpected_locale_payload_is_a_clean_error(payload):
    """The coordinator translates BrunataApiError into a retry. An
    AttributeError from assuming the payload is a dict would surface as an
    unhandled exception instead."""

    class FakeHttp:
        async def request(self, method, url, **kwargs):
            return FakeResponse(200, json_data=payload)

    client = BrunataApiClient("user@example.com", "s3cret", FakeHttp())
    _mark_logged_in(client)

    with pytest.raises(BrunataApiError):
        await client._async_ensure_lookup_tables()


@pytest.mark.parametrize(
    "address", ["first.last+1@example.com", "first.last%2B1%40example.com"]
)
def test_an_email_in_brunatas_own_message_is_removed(address):
    """The message reaches the log and the diagnostics download."""
    with pytest.raises(BrunataApiError) as caught:
        _payload(
            FakeResponse(
                200, json_data={"errorCode": "X1", "errorMessage": f"No user <{address}>."}
            )
        )
    assert "last" not in str(caught.value)
    assert str(caught.value).startswith("Brunata Online returned error X1: No user <**REDACTED**>")


def test_an_error_without_an_email_keeps_its_message():
    text = "Unexpected redirect after login: https://online.brunata.com/x"
    assert str(BrunataApiError(text)) == text


class RoutedHttp:
    """Answers by endpoint, from a list whose last entry repeats."""

    def __init__(self, **answers):
        self.answers = answers
        self.calls = []

    async def request(self, method, url, **kwargs):
        # Lets other tasks run, as a real request does.
        await asyncio.sleep(0)
        endpoint = url.rsplit("/", 1)[-1]
        self.calls.append(endpoint)
        queue = self.answers[endpoint]
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _routed_client(**answers):
    http = RoutedHttp(**answers)
    client = BrunataApiClient("user@example.com", "s3cret", http)
    _mark_logged_in(client)
    return client, http


def _tables(units):
    return FakeResponse(
        200, json_data={"mappers": {"meterType": METER_TYPES, "measurementUnit": units}}
    )


async def test_an_unknown_unit_makes_the_next_poll_fetch_the_tables_again():
    """A unit Brunata adds later is then recognised without a reload."""
    client, http = _routed_client(
        common=[_tables(["undefined"]), _tables(MEASUREMENT_UNITS)],
        metersforconsumer=[FakeResponse(200, json_data=[_meter_item("abc")])],
    )

    assert await client.async_get_meters() == {}
    assert set(await client.async_get_meters()) == {"abc"}
    assert http.calls.count("common") == 2

    # Every unit resolves now, so the tables are left alone.
    await client.async_get_meters()
    assert http.calls.count("common") == 2


@pytest.mark.parametrize(
    "failure",
    [
        FakeResponse(503),
        FakeResponse(200, json_data={"mappers": {}}),
        httpx.ConnectError("down"),
    ],
)
async def test_tables_that_cannot_be_fetched_again_do_not_cost_the_other_meters(failure):
    unknown = {**_meter_item("new"), "unit": "99"}
    client, _ = _routed_client(
        common=[_tables(MEASUREMENT_UNITS), failure],
        metersforconsumer=[FakeResponse(200, json_data=[_meter_item("abc"), unknown])],
    )

    assert set(await client.async_get_meters()) == {"abc"}
    assert set(await client.async_get_meters()) == {"abc"}
    assert client._measurement_units == MEASUREMENT_UNITS


async def test_a_rate_limit_on_the_tables_still_ends_the_poll():
    """The coordinator has to see a 429, or the pause Brunata asks for is missed."""
    client, http = _routed_client(
        common=[_tables(["undefined"]), FakeResponse(429)],
        metersforconsumer=[FakeResponse(200, json_data=[_meter_item("abc")])],
    )

    await client.async_get_meters()
    with pytest.raises(BrunataApiError) as err:
        await client.async_get_meters()
    assert err.value.status == 429
    assert http.calls.count("metersforconsumer") == 1


_PERIOD = (datetime(2025, 12, 31, tzinfo=_CET), datetime(2026, 1, 2, tzinfo=_CET))


async def test_meters_asking_about_the_same_period_share_one_request():
    client, http = _routed_client(
        common=[_tables(MEASUREMENT_UNITS)],
        consumption=[FakeResponse(200, json_data=_consumption_payload())],
        metersforconsumer=[FakeResponse(200, json_data=[])],
    )

    days = await asyncio.gather(
        *(
            client.async_get_daily_consumption(meter_id, "O", *_PERIOD)
            for meter_id in ("4711", "4711", "not listed")
        )
    )
    assert days == [[6.0, 7.0], [6.0, 7.0], None]
    assert http.calls == ["consumption"]

    # Another period is another question.
    await client.async_get_daily_consumption("4711", "O", _PERIOD[0], _PERIOD[0])
    assert http.calls.count("consumption") == 2

    # So is the same one after the next poll: the figures may have changed.
    await client.async_get_meters()
    await client.async_get_daily_consumption("4711", "O", *_PERIOD)
    assert http.calls.count("consumption") == 3


async def test_a_failed_consumption_request_is_shared_too():
    """Otherwise every meter repeats it against a server that is already down."""
    client, http = _routed_client(consumption=[FakeResponse(503)])

    results = await asyncio.gather(
        *(client.async_get_daily_consumption(str(i), "O", *_PERIOD) for i in range(8)),
        return_exceptions=True,
    )
    assert [getattr(result, "status", None) for result in results] == [503] * 8
    assert http.calls == ["consumption"]


async def test_a_cancelled_consumption_request_does_not_stop_the_other_meters():
    """Removing one sensor cancels its question, not everyone's."""
    client, _ = _routed_client(
        consumption=[FakeResponse(200, json_data=_consumption_payload())]
    )
    first, second = (
        asyncio.create_task(client.async_get_daily_consumption("4711", "O", *_PERIOD))
        for _ in range(2)
    )
    await asyncio.sleep(0)
    first.cancel()
    assert await second == [6.0, 7.0]
    assert first.cancelled()
