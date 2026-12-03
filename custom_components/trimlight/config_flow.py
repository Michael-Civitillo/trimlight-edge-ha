"""Config flow for Trimlight Edge."""
from __future__ import annotations

import logging
import socket
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.components import network
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import TrimlightApi, TrimlightApiError, TrimlightAuthError
from .const import (
    API_CREDENTIALS_URL,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_CONNECTION,
    CONF_DEVICE_CODE,
    CONF_HOST,
    CONF_NAME,
    CONNECTION_CLOUD,
    CONNECTION_LOCAL,
    DOMAIN,
)
from .local import (
    DiscoveredController,
    TrimlightLocalApi,
    TrimlightLocalNoAnswerError,
    async_discover,
)

_LOGGER = logging.getLogger(__name__)

_SECRET_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))

STEP_CLOUD_SCHEMA = vol.Schema(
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

STEP_HOST_SCHEMA = vol.Schema({vol.Required(CONF_HOST): str})


class TrimlightConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Trimlight Edge."""

    VERSION = 1

    def __init__(self) -> None:
        # Controllers found on the network when the local step opened, by
        # address, so the one the user picks need not be asked again.
        self._discovered: dict[str, DiscoveredController] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask how the lights are reached: directly, or through the cloud."""
        return self.async_show_menu(
            step_id="user", menu_options=[CONNECTION_LOCAL, CONNECTION_CLOUD]
        )

    # ------------------------------------------------------------------ #
    # Cloud account                                                        #
    # ------------------------------------------------------------------ #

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

    async def async_step_cloud(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect the clientId and clientSecret of a Trimlight cloud account."""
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
                    title=f"Trimlight ({client_id})",
                    data={
                        CONF_CLIENT_ID: client_id,
                        CONF_CLIENT_SECRET: client_secret,
                    },
                )

        return self.async_show_form(
            step_id="cloud",
            data_schema=self.add_suggested_values_to_schema(
                STEP_CLOUD_SCHEMA, suggested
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

    # ------------------------------------------------------------------ #
    # Local controller                                                     #
    # ------------------------------------------------------------------ #

    async def _async_find_controllers(self) -> dict[str, DiscoveredController]:
        """Look for controllers on the network that are not set up yet.

        Best effort: discovery is a broadcast, which does not cross subnets
        and does not leave some containers. Finding nothing only means the
        address has to be typed.
        """
        try:
            targets = [
                str(address)
                for address in await network.async_get_ipv4_broadcast_addresses(
                    self.hass
                )
            ]
            found = await async_discover(targets)
        except Exception:
            _LOGGER.debug("Looking for Trimlight controllers failed", exc_info=True)
            return {}
        configured = self._async_current_ids()
        return {
            controller.host: controller
            for controller in found
            if controller.device_code not in configured
        }

    async def _async_identify(self, host: str) -> DiscoveredController | None:
        """Ask the controller at ``host`` for its code and name, if it will say.

        The code is what lets Home Assistant recognise the controller again
        under another address. It is only available over discovery, so a
        controller that does not answer one is known by its address instead.
        """
        try:
            resolved = await self.hass.loop.getaddrinfo(
                host, None, family=socket.AF_INET, type=socket.SOCK_DGRAM
            )
            address = resolved[0][4][0]
            found = await async_discover([address], wait=1.5)
        except Exception:
            _LOGGER.debug("Could not identify the controller at %s", host, exc_info=True)
            return None
        return next((c for c in found if c.host == address), None)

    async def _async_validate_local(self, host: str) -> str | None:
        """Connect to a controller and read its state; return an error key or None."""
        api = TrimlightLocalApi(host, host, host)
        try:
            await api.get_device()
        except TrimlightLocalNoAnswerError:
            return "no_answer"
        except TrimlightApiError as err:
            _LOGGER.debug("Cannot use the controller at %s: %s", host, err)
            return "cannot_connect_local"
        except Exception:
            _LOGGER.exception("Unexpected error connecting to the controller at %s", host)
            return "unknown"
        finally:
            await api.async_close()
        return None

    async def async_step_local(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick a controller found on the network, or type one's address."""
        errors: dict[str, str] = {}
        suggested: dict[str, Any] = {}

        if user_input is None:
            self._discovered = await self._async_find_controllers()
        else:
            host = user_input[CONF_HOST].strip()
            suggested = {CONF_HOST: host}
            error = await self._async_validate_local(host)
            if error is not None:
                errors["base"] = error
            else:
                controller = self._discovered.get(host) or await self._async_identify(
                    host
                )
                # raise_on_progress=False for the same reason as in the cloud
                # step: the id comes from what the user entered.
                await self.async_set_unique_id(
                    controller.device_code if controller else host,
                    raise_on_progress=False,
                )
                # A controller already set up under another address has moved:
                # take the new address rather than refuse it.
                self._abort_if_unique_id_configured(updates={CONF_HOST: host})
                # And one set up before it could be identified is known only
                # by its address.
                self._async_abort_entries_match({CONF_HOST: host})
                title = (controller.name if controller else "") or (
                    f"Trimlight Edge ({host})"
                )
                return self.async_create_entry(
                    title=title,
                    data={
                        CONF_CONNECTION: CONNECTION_LOCAL,
                        CONF_HOST: host,
                        CONF_DEVICE_CODE: (
                            controller.device_code if controller else None
                        ),
                        CONF_NAME: title,
                    },
                )

        schema = STEP_HOST_SCHEMA
        if self._discovered:
            # A dropdown of what was found that still takes a typed address,
            # for the controller discovery did not reach.
            schema = vol.Schema(
                {
                    vol.Required(CONF_HOST): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value=controller.host,
                                    label=f"{controller.name or controller.device_code}"
                                    f" ({controller.host})",
                                )
                                for controller in self._discovered.values()
                            ],
                            custom_value=True,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    )
                }
            )
        return self.async_show_form(
            step_id="local",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the address of a controller that is already set up."""
        errors: dict[str, str] = {}
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        if entry is None:
            return self.async_abort(reason="reconfigure_failed")
        if entry.data.get(CONF_CONNECTION) != CONNECTION_LOCAL:
            return self.async_abort(reason="reconfigure_cloud")
        host = entry.data[CONF_HOST]

        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            error = await self._async_validate_local(host)
            code = entry.data.get(CONF_DEVICE_CODE)
            if error is None and code:
                controller = await self._async_identify(host)
                if controller is not None and controller.device_code != code:
                    # Pointing the entry at another controller would hand that
                    # one's lights to this one's entity and automations.
                    error = "different_controller"
            if error is not None:
                errors["base"] = error
            else:
                self.hass.config_entries.async_update_entry(
                    entry, data={**entry.data, CONF_HOST: host}
                )
                await self.hass.config_entries.async_reload(entry.entry_id)
                return self.async_abort(reason="reconfigure_successful")

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                STEP_HOST_SCHEMA, {CONF_HOST: host}
            ),
            errors=errors,
        )
