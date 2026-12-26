"""Config flow for Brunata integration."""

from __future__ import annotations

import logging
from collections.abc import Mapping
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
)
from .const import DEVICE_ID_PREFIX, DOMAIN

_LOGGER = logging.getLogger(__name__)


def _normalise_email(email: str) -> str:
    """Return the email stripped and lowercased, as it is stored and sent."""
    return email.strip().lower()


def _entry_title(email: str) -> str:
    """Return the entry title for an account."""
    return f"Brunata ({email})"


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


async def validate_input(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, Any]:
    """Validate the credentials by logging in."""
    client = await BrunataApiClient.async_create(
        hass, data[CONF_EMAIL], data[CONF_PASSWORD]
    )
    try:
        await client.async_validate_credentials()
    except BrunataAuthError as err:
        raise InvalidAuth from err
    except BrunataConnectionError as err:
        raise CannotConnect from err
    except BrunataApiError as err:
        _LOGGER.error("Brunata rejected the login attempt: %s", err)
        raise CannotConnect from err
    finally:
        await client.async_close()

    return {"title": _entry_title(data[CONF_EMAIL])}


def _meter_ids_with_a_device(hass: HomeAssistant, entry: ConfigEntry) -> set[str]:
    """Return the meter ids this entry has a device for.

    Read from the device registry, which works while the entry is not loaded.
    """
    registry = dr.async_get(hass)
    return {
        identifier.removeprefix(DEVICE_ID_PREFIX)
        for device in dr.async_entries_for_config_entry(registry, entry.entry_id)
        for domain, identifier in device.identifiers
        if domain == DOMAIN and identifier.startswith(DEVICE_ID_PREFIX)
    }


async def _async_missing_meters(
    hass: HomeAssistant, entry: ConfigEntry, data: dict[str, Any]
) -> frozenset[str]:
    """Log in with `data` and return this entry's meters the account lacks.

    An empty result means the new account reports every meter the entry has a
    device for. Meters skipped for an unresolved unit count as reported. The
    login also validates the credentials, so it runs even with no devices.
    """
    known = _meter_ids_with_a_device(hass, entry)

    client = await BrunataApiClient.async_create(
        hass, data[CONF_EMAIL], data[CONF_PASSWORD]
    )
    try:
        meters = await client.async_get_meters()
        reported = set(meters) | set(
            client.last_parse_report().unresolved_unit_meter_ids
        )
    except BrunataAuthError as err:
        raise InvalidAuth from err
    except BrunataConnectionError as err:
        raise CannotConnect from err
    except BrunataApiError as err:
        _LOGGER.error("Brunata rejected the meter lookup: %s", err)
        raise CannotConnect from err
    finally:
        await client.async_close()

    return frozenset(known - reported)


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
            await self.async_set_unique_id(user_input[CONF_EMAIL])
            self._abort_if_unique_id_configured()
            if self._address_is_configured(user_input[CONF_EMAIL]):
                return self.async_abort(reason="already_configured")
            try:
                info = await validate_input(self.hass, user_input)
                _LOGGER.debug("Config entry created")
                return self.async_create_entry(title=info["title"], data=user_input)
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unhandled error in the user step; showing 'unknown'")
                errors["base"] = "unknown"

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
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unhandled error in the reauth step; showing 'unknown'")
                errors["base"] = "unknown"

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
        entry_id and meter ids, not the address. A new address is accepted only
        if its account reports every meter this entry has a device for.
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
                # Home Assistant would accept a duplicate unique_id.
                return self.async_abort(reason="account_already_configured")

            try:
                # One login either way: the meter lookup also validates.
                if moving:
                    missing = await _async_missing_meters(
                        self.hass, entry, credentials
                    )
                else:
                    await validate_input(self.hass, credentials)
                    missing = frozenset()
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unhandled error in the reconfigure step; showing 'unknown'")
                errors["base"] = "unknown"
            else:
                if missing:
                    _LOGGER.warning(
                        "Refusing to move entry %s to another address: the new "
                        "account does not report meter(s) %s, which would be "
                        "left without data",
                        entry.entry_id,
                        ", ".join(sorted(missing)),
                    )
                    return self.async_abort(reason="meter_mismatch")

                if moving:
                    # async_update_reload_and_abort() only updates data.
                    self.hass.config_entries.async_update_entry(
                        entry, unique_id=email, title=_entry_title(email)
                    )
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

        Compares the normalised address, since the unique_id of an entry
        created before 1.4.0 may hold an unnormalised one.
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
