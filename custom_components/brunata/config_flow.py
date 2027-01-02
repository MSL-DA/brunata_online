"""Config flow for Brunata integration."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigFlowResult
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, selector

from .api import (
    BrunataApiClient,
    BrunataApiError,
    BrunataAuthError,
    BrunataConnectionError,
    log_label,
    redact_email,
    shared_names,
)
from .const import DEVICE_ID_PREFIX, DOMAIN, ENTRY_TITLE

_LOGGER = logging.getLogger(__name__)


def _normalise_email(email: str) -> str:
    """Return the email stripped and lowercased, as it is stored and sent."""
    return email.strip().lower()


# Masked password field and email keyboard; also helps password managers.
EMAIL_SELECTOR = selector.TextSelector(
    selector.TextSelectorConfig(
        type=selector.TextSelectorType.EMAIL,
        autocomplete="username",
    )
)
PASSWORD_SELECTOR = selector.TextSelector(
    selector.TextSelectorConfig(
        type=selector.TextSelectorType.PASSWORD,
        autocomplete="current-password",
    )
)


async def validate_input(hass: HomeAssistant, data: dict[str, Any]) -> frozenset[str]:
    """Log in, fetch the meters and return the ids Brunata Online reports.

    The meters are fetched because Brunata Online can accept the login and
    still refuse them, which would start reauth again right after it succeeded.
    Meters skipped for an unresolved unit count as reported.
    """
    client = await BrunataApiClient.async_create(
        hass, data[CONF_EMAIL], data[CONF_PASSWORD]
    )
    try:
        meters = await client.async_get_meters()
        return frozenset(meters) | client.last_parse_report().unresolved_unit_meter_ids
    except BrunataAuthError as err:
        raise InvalidAuth from err
    except BrunataConnectionError as err:
        raise CannotConnect from err
    except BrunataApiError as err:
        _LOGGER.error("Brunata Online rejected the login or meter lookup: %s", err)
        raise CannotConnect from err
    finally:
        await client.async_close()


def _meter_ids_with_a_device(
    hass: HomeAssistant, entries: Iterable[ConfigEntry]
) -> set[str]:
    """Return the meter ids these entries have a device for.

    Read from the device registry, which works while an entry is not loaded.
    """
    registry = dr.async_get(hass)
    return {
        identifier.removeprefix(DEVICE_ID_PREFIX)
        for entry in entries
        for device in dr.async_entries_for_config_entry(registry, entry.entry_id)
        for domain, identifier in device.identifiers
        if domain == DOMAIN and identifier.startswith(DEVICE_ID_PREFIX)
    }


def _log_names(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, str]:
    """Return the names for the log of the meters this entry has a device for.

    An older version may have stored a name with an email address in it.
    """
    names = {
        identifier.removeprefix(DEVICE_ID_PREFIX): device.name or ""
        for device in dr.async_entries_for_config_entry(
            dr.async_get(hass), entry.entry_id
        )
        for domain, identifier in device.identifiers
        if domain == DOMAIN and identifier.startswith(DEVICE_ID_PREFIX)
    }
    shared = shared_names(names)
    return {
        meter_id: redact_email(log_label(name, meter_id, shared=name in shared))
        or meter_id
        for meter_id, name in names.items()
    }


def _error_key(err: Exception, step: str) -> str:
    """Return the form error for a failed step. Call while handling `err`."""
    if isinstance(err, CannotConnect):
        return "cannot_connect"
    if isinstance(err, InvalidAuth):
        return "invalid_auth"
    _LOGGER.exception("Unhandled error in the %s step; showing 'unknown'", step)
    return "unknown"


class BrunataConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Brunata."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        # Never log user_input or the email.
        _LOGGER.debug("async_step_user called (form submitted: %s)", user_input is not None)
        errors = {}
        if user_input is not None:
            user_input = {
                **user_input,
                CONF_EMAIL: _normalise_email(user_input[CONF_EMAIL]),
            }
            # No unique_id: the only candidate is the email, and Home Assistant
            # can log a unique_id.
            if self._address_is_configured(user_input[CONF_EMAIL]):
                return self.async_abort(reason="already_configured")
            try:
                reported = await validate_input(self.hass, user_input)
            except Exception as err:  # pylint: disable=broad-except
                errors["base"] = _error_key(err, "user")
            else:
                # Another address for meters that are already set up would get
                # no sensors. An account with at least one new meter is allowed.
                if reported and reported <= _meter_ids_with_a_device(
                    self.hass,
                    self.hass.config_entries.async_entries(DOMAIN, include_ignore=False),
                ):
                    return self.async_abort(reason="meters_already_configured")

                _LOGGER.debug("Config entry created")
                return self.async_create_entry(title=ENTRY_TITLE, data=user_input)

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_EMAIL): EMAIL_SELECTOR,
                    vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Handle re-authentication when credentials are no longer valid."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the password only; the address changes in reconfigure."""
        reauth_entry = self._get_reauth_entry()
        # Entries created before 1.4.0 may hold an unnormalised address.
        email = _normalise_email(reauth_entry.data[CONF_EMAIL])
        errors = {}

        if user_input is not None:
            credentials = {
                CONF_EMAIL: email,
                CONF_PASSWORD: user_input[CONF_PASSWORD],
            }
            try:
                await validate_input(self.hass, credentials)
                _LOGGER.debug(
                    "Re-authentication successful for entry %s", reauth_entry.entry_id
                )
                return self.async_update_reload_and_abort(
                    reauth_entry,
                    data_updates=credentials,
                )
            except Exception as err:  # pylint: disable=broad-except
                errors["base"] = _error_key(err, "reauth")

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR}),
            description_placeholders={"email": email},
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the password or the email address.

        Changing the address keeps the statistics: the registries are keyed on
        entry_id and meter ids, not the address, which is only kept in data. A
        new address is accepted only if its account reports every meter this
        entry has a device for.
        """
        entry = self._get_reconfigure_entry()
        # Entries created before 1.4.0 may hold an unnormalised address.
        current_email = _normalise_email(entry.data[CONF_EMAIL])
        errors = {}

        if user_input is not None:
            email = _normalise_email(user_input[CONF_EMAIL])
            credentials = {
                CONF_EMAIL: email,
                CONF_PASSWORD: user_input[CONF_PASSWORD],
            }
            moving = email != current_email

            if moving and self._address_is_configured(email, ignore=entry):
                return self.async_abort(reason="account_already_configured")

            try:
                reported = await validate_input(self.hass, credentials)
            except Exception as err:  # pylint: disable=broad-except
                errors["base"] = _error_key(err, "reconfigure")
            else:
                # Only a new address can belong to another household.
                missing = (
                    _meter_ids_with_a_device(self.hass, [entry]) - reported
                    if moving
                    else set()
                )
                if missing:
                    names = _log_names(self.hass, entry)
                    _LOGGER.warning(
                        "Refusing to move entry %s to another address: the new "
                        "account does not report %s, which would be "
                        "left without data",
                        entry.entry_id,
                        ", ".join(sorted(names[meter_id] for meter_id in missing)),
                    )
                    return self.async_abort(reason="meter_mismatch")

                _LOGGER.debug(
                    "Reconfiguration successful for entry %s", entry.entry_id
                )
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates=credentials,
                )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_EMAIL, default=current_email): EMAIL_SELECTOR,
                    vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
                }
            ),
            errors=errors,
        )

    def _address_is_configured(
        self, email: str, *, ignore: ConfigEntry | None = None
    ) -> bool:
        """Return whether a Brunata entry, other than `ignore`, logs in as email.

        Compares the normalised address, since an entry created before 1.4.0
        may hold an unnormalised one.
        """
        return any(
            other is not ignore and _normalise_email(other.data[CONF_EMAIL]) == email
            for other in self.hass.config_entries.async_entries(
                DOMAIN, include_ignore=False
            )
        )


class CannotConnect(HomeAssistantError):
    """Error to indicate we cannot connect to the Brunata API."""


class InvalidAuth(HomeAssistantError):
    """Error to indicate there is invalid auth."""
