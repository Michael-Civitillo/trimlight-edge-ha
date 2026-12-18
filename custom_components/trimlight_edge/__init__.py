"""Trimlight Edge Home Assistant Integration."""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .api import TrimlightApi, mask_id
from .const import CONF_CLIENT_ID, CONF_CLIENT_SECRET, DOMAIN, ENTRY_TITLE
from .coordinator import TrimlightCoordinator
from .takeover import (
    async_check_legacy_folder,
    async_take_over,
    async_watch_legacy_entries,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.LIGHT]

# Set up from the UI alone; there is nothing to put in configuration.yaml.
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# The pattern designer card, and the address it is served at. The address
# carries the integration's own name, so that this version and one under
# another domain can each serve theirs.
CARD_FILE = Path(__file__).parent / "frontend" / "trimlight-pattern-designer.js"
CARD_URL = f"/{DOMAIN}/{CARD_FILE.name}"

type TrimlightConfigEntry = ConfigEntry[TrimlightCoordinator]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up what the integration has once, whatever its entries."""
    await _async_serve_card(hass)
    async_watch_legacy_entries(hass)
    return True


async def _async_serve_card(hass: HomeAssistant) -> None:
    """Serve the pattern designer card, and have the frontend load it.

    The card then shows up among the cards to add to a dashboard without
    anyone setting up a resource for it. The frontend loads the file on every
    page, which is why it is one small file that only defines the card.

    Its address ends in a digest of the file. The file itself is served to be
    kept by the browser for a month, and an update of the integration changes
    the address, so the browser fetches the new card and not the one it kept.

    A Home Assistant that runs without its frontend has no use for the card,
    and gets none: the integration works there as it always has.
    """
    if not {"http", "frontend"} <= hass.config.components:
        return
    try:
        digest = await hass.async_add_executor_job(_card_digest)
    except OSError as err:
        _LOGGER.warning(
            "The pattern designer card could not be read, so it is not"
            " offered on dashboards: %s",
            err,
        )
        return
    await hass.http.async_register_static_paths(
        [StaticPathConfig(CARD_URL, str(CARD_FILE), cache_headers=True)]
    )
    add_extra_js_url(hass, f"{CARD_URL}?v={digest}")


def _card_digest() -> str:
    """Return a short digest of the card's file. Reads it, so not for the loop."""
    return hashlib.sha256(CARD_FILE.read_bytes()).hexdigest()[:12]


async def async_setup_entry(
    hass: HomeAssistant, entry: TrimlightConfigEntry
) -> bool:
    """Set up Trimlight Edge from a config entry."""
    # First of all, and whether or not the cloud can be reached: what a 1.x
    # version set up for this account becomes this entry's. It has to be
    # done before the lights are added, or they would be added a second time
    # beside the old ones.
    await async_take_over(hass, entry)
    await async_check_legacy_folder(hass)

    client_id = entry.data[CONF_CLIENT_ID]
    # Entries made before the title was masked carry the whole Client ID in
    # it. Shorten those. A title the user gave the entry is left alone.
    if entry.title == ENTRY_TITLE.format(client_id):
        hass.config_entries.async_update_entry(
            entry, title=ENTRY_TITLE.format(mask_id(client_id))
        )

    session = async_get_clientsession(hass)
    api = TrimlightApi(
        client_id,
        entry.data[CONF_CLIENT_SECRET],
        session,
    )

    coordinator = TrimlightCoordinator(hass, entry, api)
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
