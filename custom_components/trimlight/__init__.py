"""Trimlight Edge Home Assistant Integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import TrimlightApi
from .const import (
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_CONNECTION,
    CONF_HOST,
    CONF_NAME,
    CONNECTION_LOCAL,
)
from .coordinator import TrimlightCoordinator, TrimlightLocalCoordinator
from .local import TrimlightLocalApi

PLATFORMS: list[Platform] = [Platform.LIGHT]

type TrimlightConfigEntry = ConfigEntry[TrimlightCoordinator]


def local_device_id(entry: ConfigEntry) -> str:
    """Return the device id a local entry's controller goes by.

    Prefixed so it can never be the id the cloud gives the same controller:
    someone moving from the cloud to local control has both entries for a
    while, and two entities must not claim one unique id.
    """
    return f"local_{entry.unique_id or entry.entry_id}"


async def async_setup_entry(
    hass: HomeAssistant, entry: TrimlightConfigEntry
) -> bool:
    """Set up Trimlight Edge from a config entry."""
    coordinator: TrimlightCoordinator
    if entry.data.get(CONF_CONNECTION) == CONNECTION_LOCAL:
        coordinator = TrimlightLocalCoordinator(
            hass,
            entry,
            TrimlightLocalApi(
                entry.data[CONF_HOST],
                local_device_id(entry),
                entry.data.get(CONF_NAME) or entry.title,
            ),
        )
    else:
        coordinator = TrimlightCoordinator(
            hass,
            entry,
            TrimlightApi(
                entry.data[CONF_CLIENT_ID],
                entry.data[CONF_CLIENT_SECRET],
                async_get_clientsession(hass),
            ),
        )

    # Verifies connectivity (Bronze quality rule): raises
    # ConfigEntryNotReady itself if the first refresh fails.
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: TrimlightConfigEntry
) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
