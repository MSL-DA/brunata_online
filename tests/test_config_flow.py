"""Test Brunata config flow."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import voluptuous as vol

from homeassistant import config_entries, data_entry_flow
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, selector
from pytest_homeassistant.common import MockConfigEntry

from custom_components.brunata import config_flow
from custom_components.brunata.api import (
    BrunataApiError,
    BrunataAuthError,
    BrunataConnectionError,
    ParseReport,
)
from custom_components.brunata.config_flow import (
    CannotConnect,
    InvalidAuth,
    validate_input,
)
from custom_components.brunata.const import DEVICE_ID_PREFIX, DOMAIN, ENTRY_TITLE

CREDENTIALS = {"email": "test@example.com", "password": "password123"}


def _add_meter_device(hass: HomeAssistant, entry: MockConfigEntry, meter_id: str):
    """Register the device a meter would have, without setting the entry up."""
    return dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{DEVICE_ID_PREFIX}{meter_id}")},
        name=f"Water ({meter_id})",
    )


def _schema_default(schema, key: str):
    """Return the default a form field offers, or None if it has none."""
    for marker in schema.schema:
        if marker == key:
            return marker.default() if marker.default is not vol.UNDEFINED else None
    raise AssertionError(f"{key} missing from schema")


# --- validate_input itself (stubbed in the rest of the file) ---------------


async def test_validate_input_returns_the_meters_brunata_reports(
    hass: HomeAssistant, mock_brunata_client, mock_meter
):
    """Including a meter skipped for an unresolved unit."""
    mock_brunata_client.async_get_meters = AsyncMock(return_value={"12345": mock_meter})
    mock_brunata_client.last_parse_report.return_value = ParseReport(
        frozenset({"67890"}), 2
    )

    assert await validate_input(hass, CREDENTIALS) == {"12345", "67890"}
    mock_brunata_client.async_get_meters.assert_awaited_once()


@pytest.mark.parametrize(
    ("api_error", "flow_error"),
    [
        (BrunataAuthError("credentials rejected"), InvalidAuth),
        (BrunataConnectionError("network unreachable"), CannotConnect),
        (BrunataApiError("Brunata returned 500"), CannotConnect),
    ],
)
async def test_validate_input_maps_api_errors_to_flow_errors(
    hass: HomeAssistant, mock_brunata_client, api_error, flow_error
):
    """A network problem reported as a bad password sends people off changing
    credentials that were fine. The three API error types are the whole reason
    this mapping exists, and none of them reached it before."""
    mock_brunata_client.async_get_meters = AsyncMock(side_effect=api_error)

    with pytest.raises(flow_error):
        await validate_input(hass, CREDENTIALS)


@pytest.mark.parametrize(
    "side_effect", [None, BrunataAuthError("credentials rejected")]
)
async def test_validate_input_always_closes_the_client(
    hass: HomeAssistant, mock_brunata_client, side_effect
):
    """The client owns an httpx session. Without the close, every login
    attempt — successful or not — leaks one for the life of the process, and a
    user retyping a password leaks one per attempt."""
    mock_brunata_client.async_get_meters = AsyncMock(side_effect=side_effect, return_value={})

    try:
        await validate_input(hass, CREDENTIALS)
    except InvalidAuth:
        pass

    mock_brunata_client.async_close.assert_awaited_once()


# --- The user step ---------------------------------------------------------

_VALIDATE_INPUT = "custom_components.brunata.config_flow.validate_input"



async def test_the_dialog_opens_on_the_credentials_form(hass: HomeAssistant):
    """Adding the integration asks for credentials and nothing else."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )

    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "user"
    assert not result.get("errors")


async def test_accepted_credentials_are_stored_on_a_new_entry(
    hass: HomeAssistant, mock_brunata_client
):
    """A login that goes through ends the dialog and keeps what was typed."""
    form = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )

    with patch(_VALIDATE_INPUT, return_value=frozenset()):
        result = await hass.config_entries.flow.async_configure(
            form["flow_id"], dict(CREDENTIALS)
        )
        await hass.async_block_till_done()

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["title"] == ENTRY_TITLE
    assert result["data"] == CREDENTIALS
    assert result["result"].unique_id is None


@pytest.mark.parametrize(
    ("raised", "shown"),
    [
        (InvalidAuth, "invalid_auth"),
        (CannotConnect, "cannot_connect"),
        (RuntimeError, "unknown"),
    ],
)
async def test_a_rejected_login_leaves_the_form_open_with_a_reason(
    hass: HomeAssistant, mock_brunata_client, raised, shown
):
    """Each failure has to come back as its own message on the same form."""
    form = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )

    with patch(_VALIDATE_INPUT, side_effect=raised):
        result = await hass.config_entries.flow.async_configure(
            form["flow_id"], dict(CREDENTIALS)
        )
        await hass.async_block_till_done()

    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": shown}


# --- The same meters under another address ----------------------------------


@pytest.mark.parametrize(
    ("reported", "unresolved", "created"),
    [
        ({"12345"}, set(), False),
        ({"12345", "67890"}, set(), False),
        ({"12345"}, {"67890"}, False),
        # At least one meter is new, so the account gets sensors of its own.
        ({"12345", "99999"}, set(), True),
        ({"12345"}, {"99999"}, True),
        ({"99999"}, set(), True),
        # An account without meters says nothing about a duplicate.
        (set(), set(), True),
    ],
)
async def test_an_account_whose_meters_are_all_set_up_is_refused(
    hass: HomeAssistant, mock_brunata_client, mock_meter, reported, unresolved, created
):
    """Its entry would get no sensors at all."""
    other = MockConfigEntry(
        domain=DOMAIN, data={"email": "other@example.com", "password": "password123"}
    )
    other.add_to_hass(hass)
    _add_meter_device(hass, other, "12345")
    _add_meter_device(hass, other, "67890")
    mock_brunata_client.async_get_meters = AsyncMock(
        return_value=dict.fromkeys(reported, mock_meter)
    )
    mock_brunata_client.last_parse_report.return_value = ParseReport(
        frozenset(unresolved), len(reported | unresolved)
    )

    with patch("custom_components.brunata.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}, data=CREDENTIALS
        )
        await hass.async_block_till_done()

    if created:
        assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    else:
        assert result["type"] == data_entry_flow.FlowResultType.ABORT
        assert result["reason"] == "meters_already_configured"


# --- Re-authentication ------------------------------------------------------


async def test_reauth_replaces_the_stored_password(
    hass: HomeAssistant, mock_brunata_client
):
    """Re-authenticating writes the new password onto the existing entry."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": CREDENTIALS["email"], "password": "expired-password"},
    )
    entry.add_to_hass(hass)

    form = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
    )
    assert form["type"] == data_entry_flow.FlowResultType.FORM
    assert form["step_id"] == "reauth_confirm"

    with (
        patch(_VALIDATE_INPUT, return_value=frozenset()),
        patch(
            "custom_components.brunata.BrunataDataUpdateCoordinator._async_update_data",
            return_value={},
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            form["flow_id"], {"password": CREDENTIALS["password"]}
        )
        await hass.async_block_till_done()

    assert result["type"] == data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data["password"] == CREDENTIALS["password"]


async def test_flow_reauth_invalid_auth(hass: HomeAssistant, mock_brunata_client):
    """Test that invalid credentials during reauth show an error and keep the old data."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "email": "test@example.com",
            "password": "old_password",
        },
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
    )

    with patch(
        "custom_components.brunata.config_flow.validate_input",
        side_effect=InvalidAuth,
    ):
        result2 = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"password": "still_wrong"},
        )
        await hass.async_block_till_done()

    assert result2["type"] == data_entry_flow.FlowResultType.FORM
    assert result2["step_id"] == "reauth_confirm"
    assert result2["errors"] == {"base": "invalid_auth"}
    assert entry.data["password"] == "old_password"


async def test_flow_reauth_cannot_connect(hass: HomeAssistant, mock_brunata_client):
    """Test that a connection error during reauth is shown as cannot_connect, not unknown."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "email": "test@example.com",
            "password": "old_password",
        },
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
    )

    with patch(
        "custom_components.brunata.config_flow.validate_input",
        side_effect=CannotConnect,
    ):
        result2 = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"password": "new_password123"},
        )
        await hass.async_block_till_done()

    assert result2["type"] == data_entry_flow.FlowResultType.FORM
    assert result2["errors"] == {"base": "cannot_connect"}


async def test_reauth_does_not_succeed_while_the_meters_are_refused(
    hass: HomeAssistant,
):
    """The login is accepted but the meter list answers 401. Accepting the
    password here would reload the entry, fail and ask for it again."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": "test@example.com", "password": "old_password"},
    )
    entry.add_to_hass(hass)
    form = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
    )

    with (
        patch(
            "custom_components.brunata.api.auth.BrunataAuth.async_ensure_token"
        ) as login,
        patch(
            "custom_components.brunata.api.client.async_request",
            return_value=httpx.Response(401),
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            form["flow_id"], {"password": "new_password123"}
        )

    assert login.await_count == 2
    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data["password"] == "old_password"


async def test_reauth_asks_for_the_password_only(
    hass: HomeAssistant, mock_brunata_client
):
    """The address is not a field in the reauth dialog."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": "test@example.com", "password": "old_password"},
    )
    entry.add_to_hass(hass)

    form = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
    )

    assert form["step_id"] == "reauth_confirm"
    assert [str(marker) for marker in form["data_schema"].schema] == ["password"]
    # Only our key; Home Assistant adds "name" itself.
    assert form["description_placeholders"]["email"] == "test@example.com"


async def test_credential_fields_use_selectors(hass: HomeAssistant, mock_brunata_client):
    """The password field must render masked, in all three forms that ask for
    one. A bare `str` in the schema gives an ordinary text box, so the password
    was visible while being typed. The reconfigure form is included because it
    is the newest of the three and gained its address field last."""
    def _field(schema, key):
        for marker in schema.schema:
            if marker == key:
                return schema.schema[marker]
        raise AssertionError(f"{key} missing from schema")

    def _assert_credential_fields(schema):
        email = _field(schema, "email")
        password = _field(schema, "password")
        assert isinstance(email, selector.TextSelector)
        assert isinstance(password, selector.TextSelector)
        assert email.config["type"] == selector.TextSelectorType.EMAIL
        assert password.config["type"] == selector.TextSelectorType.PASSWORD
        # Lets password managers offer the stored credentials.
        assert email.config["autocomplete"] == "username"
        assert password.config["autocomplete"] == "current-password"

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["step_id"] == "user"
    _assert_credential_fields(result["data_schema"])

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": "test@example.com", "password": "old_password"},
    )
    entry.add_to_hass(hass)

    reauth = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
    )
    assert reauth["step_id"] == "reauth_confirm"
    # The reauth form asks for the password only; see
    # test_reauth_asks_for_the_password_only.
    password = _field(reauth["data_schema"], "password")
    assert isinstance(password, selector.TextSelector)
    assert password.config["type"] == selector.TextSelectorType.PASSWORD
    assert password.config["autocomplete"] == "current-password"

    reconfigure = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )
    assert reconfigure["step_id"] == "reconfigure"
    _assert_credential_fields(reconfigure["data_schema"])


async def test_flow_user_normalises_email_before_looking_for_it(
    hass: HomeAssistant, mock_brunata_client
):
    """The lookup must be case-insensitive, otherwise the same account can
    be added twice with different casing."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": "test@example.com", "password": "password123"},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )

    with patch(
        "custom_components.brunata.config_flow.validate_input",
        return_value=frozenset(),
    ):
        result2 = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "email": "  Test@Example.COM  ",
                "password": "password123",
            },
        )
        await hass.async_block_till_done()

    assert result2["type"] == data_entry_flow.FlowResultType.ABORT
    assert result2["reason"] == "already_configured"


async def test_flow_user_stores_and_logs_in_with_the_normalised_email(
    hass: HomeAssistant, mock_brunata_client
):
    """Normalisation has to reach the credentials and the entry, not just the
    lookup.
    """
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )

    with patch(
        "custom_components.brunata.config_flow.validate_input",
        return_value=frozenset(),
    ) as validate:
        result2 = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "email": "  User@Example.COM ",
                "password": "password123",
            },
        )
        await hass.async_block_till_done()

    assert result2["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result2["data"]["email"] == "user@example.com"
    assert validate.call_args.args[1]["email"] == "user@example.com"


async def test_reauth_logs_in_with_the_normalised_email(
    hass: HomeAssistant, mock_brunata_client
):
    """Same on the reauth path. The address is taken from the entry, and an
    entry created before 1.4.0 can hold it padded and in mixed case: sent as
    stored, Keycloak would reject it and the user would be told the new
    password was wrong."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": " User@Example.COM  ", "password": "old"},
    )
    entry.add_to_hass(hass)

    reauth = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
    )

    with patch(
        "custom_components.brunata.config_flow.validate_input",
        return_value=frozenset(),
    ) as validate, patch(
        "custom_components.brunata.BrunataDataUpdateCoordinator._async_update_data",
        return_value={},
    ):
        result = await hass.config_entries.flow.async_configure(
            reauth["flow_id"],
            {"password": "new-password"},
        )
        await hass.async_block_till_done()

    assert result["type"] == data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert validate.call_args.args[1]["email"] == "user@example.com"
    assert entry.data["email"] == "user@example.com"
    assert entry.data["password"] == "new-password"


# --- reconfigure -----------------------------------------------------------


async def test_reconfigure_updates_the_password(
    hass: HomeAssistant, mock_brunata_client
):
    """Changing a password in Brunata Online should not require a failure first."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Brunata (test@example.com)",
        data={"email": "test@example.com", "password": "old_password"},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )
    assert result["step_id"] == "reconfigure"
    # The stored address is offered back, so leaving the field alone is a
    # password change and nothing else.
    assert _schema_default(result["data_schema"], "email") == "test@example.com"

    with patch(
        "custom_components.brunata.config_flow.validate_input",
        return_value=frozenset(),
    ) as validate:
        result2 = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"email": "test@example.com", "password": "new_password123"},
        )
        await hass.async_block_till_done()

    assert result2["type"] == data_entry_flow.FlowResultType.ABORT
    assert result2["reason"] == "reconfigure_successful"
    assert entry.data["password"] == "new_password123"
    # The address is unchanged, so a login is still attempted with both halves
    # of the credentials.
    assert validate.call_args.args[1]["email"] == "test@example.com"
    assert entry.data["email"] == "test@example.com"


async def test_reconfigure_with_the_same_address_accepts_a_missing_meter(
    hass: HomeAssistant, mock_brunata_client
):
    """A meter Brunata has dismounted must not block a password change."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": "test@example.com", "password": "old_password"},
    )
    entry.add_to_hass(hass)
    _add_meter_device(hass, entry, "12345")

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )

    with patch(
        "custom_components.brunata.config_flow.validate_input",
        return_value=frozenset(),
    ):
        result2 = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"email": "test@example.com", "password": "new_password123"},
        )
        await hass.async_block_till_done()

    assert result2["reason"] == "reconfigure_successful"


async def test_reconfigure_normalises_an_address_stored_before_1_4_0(
    hass: HomeAssistant, mock_brunata_client
):
    """The stored address is normalised on the way out, not assumed to be clean."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": "  User@Example.COM ", "password": "old_password"},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )
    assert _schema_default(result["data_schema"], "email") == "user@example.com"

    with patch(
        "custom_components.brunata.config_flow.validate_input",
        return_value=frozenset(),
    ) as validate:
        result2 = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"email": "user@example.com", "password": "new_password123"},
        )
        await hass.async_block_till_done()

    assert result2["type"] == data_entry_flow.FlowResultType.ABORT
    assert validate.call_args.args[1]["email"] == "user@example.com"
    # And written back, so the entry corrects itself rather than staying odd
    # until someone deletes and re-adds it.
    assert entry.data["email"] == "user@example.com"
    assert entry.data["password"] == "new_password123"


async def test_reconfigure_keeps_the_old_password_when_the_new_one_is_wrong(
    hass: HomeAssistant, mock_brunata_client
):
    """A rejected password must not be written to the entry. Otherwise a typo
    replaces working credentials with broken ones and reauth starts on the next
    poll — the exact failure this step exists to avoid."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": "test@example.com", "password": "old_password"},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )

    with patch(
        "custom_components.brunata.config_flow.validate_input",
        side_effect=InvalidAuth,
    ):
        result2 = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"email": "test@example.com", "password": "wrong_password"},
        )

    assert result2["type"] == data_entry_flow.FlowResultType.FORM
    assert result2["errors"] == {"base": "invalid_auth"}
    assert entry.data["password"] == "old_password"


# --- reconfigure: moving the entry to a new address ------------------------


async def test_reconfigure_moves_the_address_when_the_meters_match(
    hass: HomeAssistant, mock_brunata_client, mock_meter
):
    """The whole point of the step: a Brunata account reached under a new
    e-mail keeps its history.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Brunata (old@example.com)",
        data={"email": "old@example.com", "password": "password123"},
    )
    entry.add_to_hass(hass)
    device = _add_meter_device(hass, entry, "12345")
    mock_brunata_client.async_get_meters = AsyncMock(return_value={"12345": mock_meter})

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )
    result2 = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"email": "  New@Example.COM ", "password": "password123"},
    )
    await hass.async_block_till_done()

    assert result2["type"] == data_entry_flow.FlowResultType.ABORT
    assert result2["reason"] == "reconfigure_successful"
    # Written in its normalised form, and only in data.
    assert entry.data["email"] == "new@example.com"
    assert entry.unique_id is None
    assert entry.title == "Brunata"
    # And the device the statistics hang off is the one that was there before.
    assert dr.async_get(hass).async_get(device.id) is not None


async def test_reconfigure_refuses_an_address_missing_a_known_meter(
    hass: HomeAssistant, mock_brunata_client, mock_meter, caplog
):
    """A partial match is the one case where statistics can actually be lost."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": "old@example.com", "password": "password123"},
    )
    entry.add_to_hass(hass)
    _add_meter_device(hass, entry, "12345")
    _add_meter_device(hass, entry, "67890")
    # The new account reports only one of the two.
    mock_brunata_client.async_get_meters = AsyncMock(return_value={"12345": mock_meter})

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )
    result2 = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"email": "new@example.com", "password": "password123"},
    )
    await hass.async_block_till_done()

    assert result2["type"] == data_entry_flow.FlowResultType.ABORT
    assert result2["reason"] == "meter_mismatch"
    assert "does not report Water (67890), which" in caplog.text
    # Nothing was written on the way to the abort.
    assert entry.data["email"] == "old@example.com"
    assert entry.data["email"] == "old@example.com"


async def test_log_names_come_from_the_devices(hass: HomeAssistant):
    """Without an email address an older version may have stored."""
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    for meter_id, name in (
        ("1", "Radiator - Kitchen"),
        ("2", "Radiator - Kitchen"),
        ("3", "Radiator - private.person@example.com"),
    ):
        registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, f"{DEVICE_ID_PREFIX}{meter_id}")},
            name=name,
        )

    assert config_flow._log_names(hass, entry) == {
        "1": "Radiator - Kitchen (1)",
        "2": "Radiator - Kitchen (2)",
        "3": "Radiator - **REDACTED**",
    }


async def test_reconfigure_counts_a_meter_with_an_unresolved_unit_as_present(
    hass: HomeAssistant, mock_brunata_client, mock_meter
):
    """A meter Brunata reported but whose unit code did not resolve is still on
    the wall.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": "old@example.com", "password": "password123"},
    )
    entry.add_to_hass(hass)
    _add_meter_device(hass, entry, "12345")
    _add_meter_device(hass, entry, "67890")
    mock_brunata_client.async_get_meters = AsyncMock(return_value={"12345": mock_meter})
    mock_brunata_client.last_parse_report = MagicMock(
        return_value=ParseReport(frozenset({"67890"}), 2)
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )
    result2 = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"email": "new@example.com", "password": "password123"},
    )
    await hass.async_block_till_done()

    assert result2["reason"] == "reconfigure_successful"
    assert entry.data["email"] == "new@example.com"


async def test_an_account_stored_before_1_4_0_cannot_be_added_again(
    hass: HomeAssistant, mock_brunata_client
):
    """Such an entry can hold an unnormalised address."""
    MockConfigEntry(
        domain=DOMAIN,
        data={"email": "Test@Example.com", "password": "password123"},
    ).add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}, data=CREDENTIALS
    )

    assert result["type"] == data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert mock_brunata_client.async_get_meters.await_count == 0


@pytest.mark.parametrize("stored", ["taken@example.com", "Taken@Example.com"])
async def test_reconfigure_refuses_an_address_another_entry_already_has(
    hass: HomeAssistant, mock_brunata_client, stored
):
    """Two entries for one account would poll the same meters twice."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": "old@example.com", "password": "password123"},
    )
    entry.add_to_hass(hass)
    other = MockConfigEntry(
        domain=DOMAIN,
        data={"email": stored, "password": "password123"},
    )
    other.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )
    result2 = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"email": "taken@example.com", "password": "password123"},
    )
    await hass.async_block_till_done()

    assert result2["type"] == data_entry_flow.FlowResultType.ABORT
    assert result2["reason"] == "account_already_configured"
    assert entry.data["email"] == "old@example.com"
    assert mock_brunata_client.async_get_meters.await_count == 0


async def test_reconfigure_moving_still_checks_the_password(
    hass: HomeAssistant, mock_brunata_client
):
    """An entry with no devices yet has no meters to compare, and that must not
    turn into "accept whatever was typed".
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": "old@example.com", "password": "password123"},
    )
    entry.add_to_hass(hass)
    mock_brunata_client.async_get_meters = AsyncMock(
        side_effect=BrunataAuthError("credentials rejected")
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )
    result2 = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"email": "new@example.com", "password": "wrong_password"},
    )

    assert result2["type"] == data_entry_flow.FlowResultType.FORM
    assert result2["errors"] == {"base": "invalid_auth"}
    assert entry.data["email"] == "old@example.com"
    assert entry.data["password"] == "password123"


async def test_reconfigure_shows_cannot_connect_while_moving(
    hass: HomeAssistant, mock_brunata_client
):
    """A network problem during the meter listing must not read as a bad
    password, for the same reason it must not on the other two paths: it sends
    people off changing credentials that were fine."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": "old@example.com", "password": "password123"},
    )
    entry.add_to_hass(hass)
    _add_meter_device(hass, entry, "12345")
    mock_brunata_client.async_get_meters = AsyncMock(
        side_effect=BrunataConnectionError("network unreachable")
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )
    result2 = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"email": "new@example.com", "password": "password123"},
    )

    assert result2["type"] == data_entry_flow.FlowResultType.FORM
    assert result2["errors"] == {"base": "cannot_connect"}
    assert entry.data["email"] == "old@example.com"


async def test_reconfigure_closes_the_client_after_listing_meters(
    hass: HomeAssistant, mock_brunata_client, mock_meter
):
    """The meter listing builds its own client, which owns an httpx session.
    Without the close, every attempt at moving an address leaks one for the
    life of the process.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": "old@example.com", "password": "password123"},
    )
    entry.add_to_hass(hass)
    _add_meter_device(hass, entry, "12345")
    _add_meter_device(hass, entry, "67890")
    mock_brunata_client.async_get_meters = AsyncMock(return_value={"12345": mock_meter})

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )
    result2 = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"email": "new@example.com", "password": "password123"},
    )
    await hass.async_block_till_done()

    assert result2["reason"] == "meter_mismatch"
    assert mock_brunata_client.async_close.await_count == 1


# --- translations ----------------------------------------------------------

TRANSLATIONS = sorted(
    (Path(config_flow.__file__).parent / "translations").glob("*.json")
)


@pytest.mark.parametrize("path", TRANSLATIONS, ids=lambda path: path.stem)
def test_every_login_field_has_a_help_text(path: Path):
    """In every language, and with the same keys as the English file."""
    config = json.loads(path.read_text(encoding="utf-8"))["config"]
    english = json.loads(path.with_name("en.json").read_text(encoding="utf-8"))["config"]

    for step in config["step"].values():
        assert step["data_description"].keys() == step["data"].keys()
        assert all(step["data_description"].values())
    for section in ("step", "error", "abort"):
        assert config[section].keys() == english[section].keys()
