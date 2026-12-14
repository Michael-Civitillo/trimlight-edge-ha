"""Config flow for Trimlight Edge."""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    SOURCE_IMPORT,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
)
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
from .takeover import (
    async_legacy_entries,
    async_legacy_entry_for,
    legacy_title,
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
        # Someone who updated from before 2.0.0 is here for the setup they
        # already have, so that is offered before the form.
        if user_input is None and self._async_entries_to_move():
            return await self.async_step_move()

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

    def _async_entries_to_move(self) -> list[ConfigEntry]:
        """Return the 1.x entries the user can move here.

        Not one whose account this integration already has an entry for, and
        not one the user has disabled: moving it would switch it back on.
        """
        configured = {
            entry.unique_id for entry in self._async_current_entries()
        }
        return [
            entry
            for entry in async_legacy_entries(self.hass)
            if entry.disabled_by is None
            and entry.data[CONF_CLIENT_ID] not in configured
        ]

    async def async_step_move(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer to move what a 1.x version set up, and do it on submit.

        Reached by adding the integration by hand, which is how anyone who
        went from 1.5.0 or older straight to 2.0.0 gets here: those versions
        do not hand their entries over themselves.
        """
        entries = self._async_entries_to_move()
        if not entries:
            return await self.async_step_user()

        if user_input is not None:
            first, *others = entries
            # A flow makes one entry. Each further account gets a flow of
            # its own, which needs nothing from the user.
            for other in others:
                self.hass.async_create_task(
                    self.hass.config_entries.flow.async_init(
                        DOMAIN,
                        context={"source": SOURCE_IMPORT},
                        data=_credentials(other),
                    ),
                    f"{DOMAIN} move of a 1.x entry",
                )
            return await self.async_step_import(_credentials(first))

        return self.async_show_form(
            step_id="move",
            description_placeholders={
                "accounts": ", ".join(legacy_title(entry) for entry in entries)
            },
        )

    async def async_step_import(
        self, import_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Make an entry for an account a 1.x version set up.

        1.6.0 starts this flow with an entry's Client ID and Client Secret
        once it finds this integration installed, and the move step above
        ends here too. Nothing is asked of the user and nothing is asked of
        the cloud: the credentials were in use a moment ago, and an entry
        made with ones the cloud has stopped taking asks for new ones the
        way any entry does. Setting the new entry up is what takes the old
        one over; see ``takeover.py``.
        """
        client_id = import_data[CONF_CLIENT_ID]
        # raise_on_progress=False for the reason given in the user step: no
        # second flow for the same account should end on a reason that has
        # no text.
        await self.async_set_unique_id(client_id, raise_on_progress=False)
        self._abort_if_unique_id_configured()

        old = async_legacy_entry_for(self.hass, client_id)
        return self.async_create_entry(
            title=(
                legacy_title(old)
                if old is not None
                else ENTRY_TITLE.format(mask_id(client_id))
            ),
            data={
                CONF_CLIENT_ID: client_id,
                CONF_CLIENT_SECRET: import_data[CONF_CLIENT_SECRET],
            },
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


def _credentials(entry: ConfigEntry) -> dict[str, str]:
    """Return what the import step takes, from a 1.x entry."""
    return {
        CONF_CLIENT_ID: entry.data[CONF_CLIENT_ID],
        CONF_CLIENT_SECRET: entry.data[CONF_CLIENT_SECRET],
    }
