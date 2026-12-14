"""Trimlight Edge Home Assistant Integration."""

from __future__ import annotations

import logging
from functools import partial

from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.start import async_at_started
from homeassistant.loader import IntegrationNotFound, async_get_integration

from .api import TrimlightApi, mask_id
from .const import (
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    DOMAIN,
    ENTRY_TITLE,
    SUCCESSOR_DOMAIN,
)
from .coordinator import TrimlightCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.LIGHT]

# ``hass.data`` key for the ids of entries whose hand-over is waiting, under
# way, or has been made since Home Assistant started. See
# ``_async_request_hand_over``.
_DATA_HAND_OVER = f"{DOMAIN}_hand_over"

type TrimlightConfigEntry = ConfigEntry[TrimlightCoordinator]


async def async_setup_entry(
    hass: HomeAssistant, entry: TrimlightConfigEntry
) -> bool:
    """Set up Trimlight Edge from a config entry."""
    # Asked for before anything that can fail, so an entry this version
    # cannot set up (the cloud is down, the secret was rejected) is still
    # offered to the version that replaces it.
    _async_request_hand_over(hass, entry.entry_id)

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


@callback
def _async_request_hand_over(hass: HomeAssistant, entry_id: str) -> None:
    """Have an entry offered to the successor once Home Assistant has started.

    Setup runs again on every retry and reload, so this is asked for many
    times over; an entry is offered once for each run of Home Assistant. Until
    it has been, one request is kept waiting, and the rest are dropped.

    The wait for the start is deliberately not tied to the setup that asked.
    Home Assistant cancels what a setup registered when that setup fails, and
    a secret rejected during startup is a failure nothing retries, so the
    entry would never be offered.
    """
    claimed: set[str] = hass.data.setdefault(_DATA_HAND_OVER, set())
    if entry_id in claimed:
        return
    claimed.add(entry_id)
    async_at_started(
        hass, partial(_async_schedule_hand_over, entry_id=entry_id)
    )


@callback
def _async_schedule_hand_over(hass: HomeAssistant, *, entry_id: str) -> None:
    """Start the hand-over as a task of its own.

    Home Assistant runs this at once when it has already started, which is in
    the middle of the entry's setup. The task belongs to Home Assistant and
    not to the entry, because the successor unloads this entry from inside
    the flow the task is waiting on, and a task tied to the entry would be
    cancelled by that unload with the takeover half done.
    """
    hass.async_create_task(
        _async_hand_over(hass, entry_id),
        f"{DOMAIN} hand-over to {SUCCESSOR_DOMAIN}",
        eager_start=False,
    )


async def _async_hand_over(hass: HomeAssistant, entry_id: str) -> None:
    """Offer an entry to the successor, and keep track of whether it was."""
    offered = False
    try:
        offered = await _async_offer_to_successor(hass, entry_id)
    finally:
        if not offered:
            # Nothing was handed over, so the next setup may ask again: by
            # then the successor may have been installed.
            hass.data[_DATA_HAND_OVER].discard(entry_id)


async def _async_offer_to_successor(hass: HomeAssistant, entry_id: str) -> bool:
    """Offer an entry to the integration that replaces this one, if installed.

    From 2.0.0 this integration's domain is ``trimlight_edge``. HACS installs
    that version into a folder of its own and leaves this one where it is, so
    after the update it is still this code Home Assistant runs for the entries
    it has. Nothing would ever start the new code, so this does: it opens the
    successor's import flow with the entry's credentials. Everything after
    that is the successor's to do: make its own entry, take over the devices
    and entities, and remove this entry.

    This entry carries on as it was in the meantime, and stays that way if
    the successor is not installed or does not take it.

    Returns whether the successor's flow was started.
    """
    try:
        successor = await async_get_integration(hass, SUCCESSOR_DOMAIN)
    except IntegrationNotFound:
        return False
    # Only a custom integration can be this one's next version, and it has
    # to have a flow to hand the credentials to.
    if successor.is_built_in or not successor.config_flow:
        return False

    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None:
        return False
    # Let a setup of this entry that is still running finish first. The
    # successor unloads the entry, which Home Assistant refuses mid-setup.
    # Then get back in line once more: a removal the user asked for during
    # that setup is waiting on the same lock behind this, and has to have
    # happened before the entry is looked at again.
    for _ in range(2):
        async with entry.setup_lock:
            pass
    if (
        hass.config_entries.async_get_entry(entry_id) is None
        or entry.disabled_by is not None
        # Set up and then taken down again: someone wants it out of use.
        or entry.state is ConfigEntryState.NOT_LOADED
    ):
        return False

    _LOGGER.info(
        "Handing the Trimlight entry '%s' over to the %s integration",
        entry.title,
        SUCCESSOR_DOMAIN,
    )
    try:
        result = await hass.config_entries.flow.async_init(
            SUCCESSOR_DOMAIN,
            context={"source": SOURCE_IMPORT},
            data={
                CONF_CLIENT_ID: entry.data[CONF_CLIENT_ID],
                CONF_CLIENT_SECRET: entry.data[CONF_CLIENT_SECRET],
            },
        )
    except Exception:
        # Whatever goes wrong in another integration's flow must not take
        # this one's lights with it; they keep working from this entry.
        _LOGGER.exception(
            "The %s integration could not take over the Trimlight entry '%s'; "
            "it stays with this integration",
            SUCCESSOR_DOMAIN,
            entry.title,
        )
        return True

    if result["type"] is FlowResultType.ABORT:
        _LOGGER.info(
            "The %s integration did not take over the Trimlight entry '%s' "
            "(%s); it stays with this integration",
            SUCCESSOR_DOMAIN,
            entry.title,
            result.get("reason"),
        )
    elif result["type"] is not FlowResultType.CREATE_ENTRY:
        # The successor has something to ask first. Its flow is left open
        # for the user to finish, under Settings > Devices & services.
        _LOGGER.info(
            "The %s integration is waiting for the user before it takes over "
            "the Trimlight entry '%s'; until then it stays with this "
            "integration",
            SUCCESSOR_DOMAIN,
            entry.title,
        )
    return True
