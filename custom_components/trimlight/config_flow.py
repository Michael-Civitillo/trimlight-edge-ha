"""Config flow for Trimlight Edge."""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import TrimlightApi, TrimlightApiError, TrimlightAuthError, mask_id
from .const import (
    API_CREDENTIALS_URL,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    DOMAIN,
    ENTRY_TITLE,
)

_LOGGER = logging.getLogger(__name__)

_SECRET_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_CLIENT_ID): str,
        vol.Required(CONF_CLIENT_SECRET): _SECRET_SELECTOR,
    }
)

STEP_REAUTH_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_CLIENT_SECRET): _SECRET_SELECTOR,
    }
)


class TrimlightConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Trimlight Edge."""

    VERSION = 1

    async def _async_validate(
        self, client_id: str, client_secret: str
    ) -> str | None:
        """Try the credentials against the API; return an error key or None."""
        api = TrimlightApi(
            client_id, client_secret, async_get_clientsession(self.hass)
        )
        try:
            await api.get_devices()
        except TrimlightAuthError:
            return "invalid_auth"
        except TrimlightApiError:
            return "cannot_connect"
        except Exception:
            _LOGGER.exception("Unexpected error validating Trimlight credentials")
            return "unknown"
        return None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step: collect clientId and clientSecret."""
        errors: dict[str, str] = {}
        # Values to put back in the form if it has to be shown again, so a
        # failed attempt doesn't send the user back to their password manager
        # for both fields. The secret's selector renders it masked.
        suggested: dict[str, Any] = {}

        if user_input is not None:
            # Credentials are pasted; stray whitespace or a trailing newline
            # would only show up as a baffling "invalid auth".
            client_id = user_input[CONF_CLIENT_ID].strip()
            client_secret = user_input[CONF_CLIENT_SECRET].strip()
            suggested = {
                CONF_CLIENT_ID: client_id,
                CONF_CLIENT_SECRET: client_secret,
            }
            # Catch a duplicate account before a round trip to the cloud.
            #
            # raise_on_progress=False because this id comes from what the user
            # typed, not from discovery. With the default, a failed attempt
            # leaves this flow in progress still holding the id, and the user's
            # next attempt with the same id aborts on "already_in_progress" —
            # a reason this integration has no translation for, so the dialog
            # would show the bare key and dead-end.
            await self.async_set_unique_id(client_id, raise_on_progress=False)
            self._abort_if_unique_id_configured()
            error = await self._async_validate(client_id, client_secret)
            if error is not None:
                errors["base"] = error
            else:
                return self.async_create_entry(
                    title=ENTRY_TITLE.format(mask_id(client_id)),
                    data={
                        CONF_CLIENT_ID: client_id,
                        CONF_CLIENT_SECRET: client_secret,
                    },
                )

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                STEP_USER_SCHEMA, suggested
            ),
            description_placeholders={"apply_url": API_CREDENTIALS_URL},
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle reauth when the API rejects the stored credentials."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect a new client secret and revalidate."""
        errors: dict[str, str] = {}
        entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        if entry is None:
            return self.async_abort(reason="reauth_failed")

        if user_input is not None:
            client_secret = user_input[CONF_CLIENT_SECRET].strip()
            error = await self._async_validate(
                entry.data[CONF_CLIENT_ID], client_secret
            )
            if error is not None:
                errors["base"] = error
            else:
                self.hass.config_entries.async_update_entry(
                    entry, data={**entry.data, CONF_CLIENT_SECRET: client_secret}
                )
                await self.hass.config_entries.async_reload(entry.entry_id)
                return self.async_abort(reason="reauth_successful")

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=STEP_REAUTH_SCHEMA,
            description_placeholders={
                CONF_CLIENT_ID: entry.data[CONF_CLIENT_ID]
            },
            errors=errors,
        )
