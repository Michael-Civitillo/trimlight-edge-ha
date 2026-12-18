"""Taking over from this integration's 1.x versions.

Up to 1.6.0 the integration's domain was ``trimlight``. Home Assistant
2026.12 ships an integration of its own under that name, so from 2.0.0 this
one is ``trimlight_edge``. A config entry belongs to a domain for good, so
what a 1.x version set up cannot simply be renamed. It is taken over: this
integration gets an entry of its own for the account, the devices and
entities of the old entry are moved to it, and the old entry is removed.
Entity ids, names, areas and history stay as they were, because the entities
are the same registry entries under a new owner.

An entry for an account is made in one of two ways. 1.6.0 hands the
credentials to this integration's import flow once Home Assistant has
started. Anyone who went from an older version straight to 2.0.0 adds the
integration by hand, and the config flow offers the move. Either way the
takeover itself happens here, when the new entry is set up, so an entry made
by typing the credentials in takes over just the same.

HACS installs 2.0.0 into a folder of its own and leaves the 1.x folder where
it is. Once nothing is left under the old domain that folder is dead weight,
and it keeps Home Assistant's own Trimlight integration from being used. A
repair issue offers to delete it; see ``repairs.py``.
"""

from __future__ import annotations

import inspect
import json
import logging
import shutil
from pathlib import Path

from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
    OperationNotAllowed,
)
from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.loader import async_get_custom_components

from .api import mask_id
from .const import (
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    DOMAIN,
    ENTRY_TITLE,
    LEGACY_DOMAIN,
    LEGACY_NAME,
)

_LOGGER = logging.getLogger(__name__)

ISSUE_LEGACY_FOLDER = "legacy_folder"

# How a device is given to another config entry. In newer Home Assistant (it
# is so in 2026.10) a device has a single owning entry and is moved to it;
# before that it had a set of entries, and the old one drops out when that
# entry is removed. CI runs the tests against both.
_DEVICE_OWNER = (
    "new_config_entry_id"
    if "new_config_entry_id"
    in inspect.signature(dr.DeviceRegistry.async_update_device).parameters
    else "add_config_entry_id"
)


def _is_ours(entry: ConfigEntry) -> bool:
    """Whether an entry under the old domain was made by this integration.

    The domain is now also Home Assistant's own Trimlight integration's, whose
    entries hold a host and no credentials. Those are never touched.
    """
    return bool(
        entry.data.get(CONF_CLIENT_ID) and entry.data.get(CONF_CLIENT_SECRET)
    )


@callback
def async_legacy_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    """Return the entries the 1.x versions left under the old domain."""
    return [
        entry
        for entry in hass.config_entries.async_entries(LEGACY_DOMAIN)
        if _is_ours(entry)
    ]


def legacy_title(entry: ConfigEntry) -> str:
    """Return a 1.x entry's title in a form fit to be shown, kept and logged.

    1.5.0 took the Client ID out of entry titles, but only for an entry it
    set up. One last set up by 1.4.1 or older is still titled with the whole
    of it, and Home Assistant prints titles in its own log lines.
    """
    client_id = entry.data[CONF_CLIENT_ID]
    if entry.title == ENTRY_TITLE.format(client_id):
        return ENTRY_TITLE.format(mask_id(client_id))
    return entry.title


@callback
def async_legacy_entry_for(
    hass: HomeAssistant, client_id: str
) -> ConfigEntry | None:
    """Return the 1.x entry for an account, if there still is one."""
    for entry in async_legacy_entries(hass):
        if entry.data[CONF_CLIENT_ID] == client_id:
            return entry
    return None


async def async_take_over(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Take over what the 1.x entry for this entry's account has.

    Called at the start of the entry's setup, before its lights are added:
    with the old entry's entities still in the registry under the old domain,
    the lights would be added a second time, as ``light.<name>_2``. So when
    the takeover cannot be done yet, the setup is put off with
    ``ConfigEntryNotReady`` and Home Assistant tries it again.
    """
    old = async_legacy_entry_for(hass, entry.data[CONF_CLIENT_ID])
    if old is None:
        return
    # Never ``old.title`` as it is: it may hold the whole Client ID.
    title = legacy_title(old)

    # While Home Assistant is starting, the old entry may be about to be set
    # up, or in the middle of it, and removing it then leaves that setup
    # running for an entry that no longer exists. An entry that is not ready
    # during startup is set up again when Home Assistant has started.
    if hass.state is not CoreState.running:
        raise ConfigEntryNotReady(
            "Waiting for Home Assistant to start before taking over the "
            f"Trimlight entry '{title}' from version 1.x"
        )

    try:
        unloaded = await hass.config_entries.async_unload(old.entry_id)
    except OperationNotAllowed:
        # Home Assistant's own message names the entry by its title, and with
        # debug logging on it would be printed as this one's cause.
        raise ConfigEntryNotReady(
            f"The Trimlight entry '{title}' from version 1.x cannot be "
            f"unloaded while it is in the state '{old.state.value}'"
        ) from None
    if not unloaded:
        raise ConfigEntryNotReady(
            f"The Trimlight entry '{title}' from version 1.x did not unload"
        )

    _LOGGER.info("Taking over the Trimlight entry '%s' from version 1.x", title)
    # No await between here and the removal of the old entry: nothing gets to
    # see the registries half moved.
    device_registry = dr.async_get(hass)
    devices = dr.async_entries_for_config_entry(device_registry, old.entry_id)
    # Entities first. Where a device has one owner, moving the device removes
    # the entities its old owner still has on it.
    moved = _move_entities(hass, old, entry)
    _move_devices(device_registry, devices, entry)

    # The entry itself: what the user called it, and how they set it.
    hass.config_entries.async_update_entry(
        entry,
        title=title,
        pref_disable_new_entities=old.pref_disable_new_entities,
        pref_disable_polling=old.pref_disable_polling,
    )
    # Removes the old entry and whatever is still registered to it.
    await hass.config_entries.async_remove(old.entry_id)
    _LOGGER.info(
        "Took over the Trimlight entry '%s' from version 1.x: %d device(s), "
        "%d entity(ies)",
        title,
        len(devices),
        moved,
    )


def _move_entities(
    hass: HomeAssistant, old: ConfigEntry, new: ConfigEntry
) -> int:
    """Move the old entry's entities to the new entry and domain."""
    entity_registry = er.async_get(hass)
    moved = 0
    for entity in er.async_entries_for_config_entry(
        entity_registry, old.entry_id
    ):
        if entity.platform != LEGACY_DOMAIN:
            continue
        if entity_registry.async_get_entity_id(
            entity.domain, DOMAIN, entity.unique_id
        ):
            # This domain already has an entity for the same light. The old
            # one goes with the old entry.
            _LOGGER.warning(
                "Not taking over %s: this integration already has an entity "
                "for the same light",
                entity.entity_id,
            )
            continue
        # An unloaded entity leaves an "unavailable" placeholder state, and
        # the registry only moves an entity that has no state.
        hass.states.async_remove(entity.entity_id)
        try:
            entity_registry.async_update_entity_platform(
                entity.entity_id, DOMAIN, new_config_entry_id=new.entry_id
            )
        except (ValueError, HomeAssistantError) as err:
            _LOGGER.warning(
                "Could not take over %s (%s); the light will be added again, "
                "without the name, area and other settings it had",
                entity.entity_id,
                err,
            )
            continue
        # An entity that was disabled because its entry was has to come back
        # with an entry that is not. One the user disabled stays disabled.
        if (
            entity.disabled_by is er.RegistryEntryDisabler.CONFIG_ENTRY
            and new.disabled_by is None
        ):
            entity_registry.async_update_entity(entity.entity_id, disabled_by=None)
        # Put the placeholder back. If the setup does not get as far as
        # adding the lights (the cloud is down, the secret was rejected),
        # they show as unavailable, as they did, and not as missing.
        current = entity_registry.async_get(entity.entity_id)
        if current is not None and current.disabled_by is None:
            current.write_unavailable_state(hass)
        moved += 1
    return moved


def _move_devices(
    device_registry: dr.DeviceRegistry,
    devices: list[dr.DeviceEntry],
    new: ConfigEntry,
) -> None:
    """Give the old entry's devices to the new entry, under the new domain."""
    for device in devices:
        identifiers = {
            (DOMAIN if domain == LEGACY_DOMAIN else domain, value)
            for domain, value in device.identifiers
        }
        try:
            device_registry.async_update_device(
                device.id,
                new_identifiers=identifiers,
                **{_DEVICE_OWNER: new.entry_id},
            )
        except HomeAssistantError as err:
            _LOGGER.warning(
                "Could not take over the device %s (%s); it will be added "
                "again",
                device.name_by_user or device.name,
                err,
            )
            continue
        current = device_registry.async_get(device.id)
        if (
            current is not None
            and current.disabled_by is dr.DeviceEntryDisabler.CONFIG_ENTRY
            and new.disabled_by is None
        ):
            device_registry.async_update_device(device.id, disabled_by=None)


# --------------------------------------------------------------------------- #
# The folder of the 1.x versions                                               #
# --------------------------------------------------------------------------- #


async def async_legacy_folder(hass: HomeAssistant) -> Path | None:
    """Return the folder a 1.x version is still installed in, if any.

    That is ``custom_components/trimlight``, and only when it holds this
    integration: anything else at that path is none of its business.
    """
    custom = await async_get_custom_components(hass)
    legacy = custom.get(LEGACY_DOMAIN)
    if legacy is None or legacy.name != LEGACY_NAME:
        return None
    folder = Path(legacy.file_path)
    # Home Assistant goes on listing an integration it has loaded after its
    # files are gone, until it restarts.
    if not await hass.async_add_executor_job(_holds_legacy_version, folder):
        return None
    return folder


def _holds_legacy_version(folder: Path) -> bool:
    """Whether a folder is ``custom_components/trimlight`` with 1.x in it."""
    if folder.name != LEGACY_DOMAIN or folder.parent.name != "custom_components":
        return False
    try:
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (
        isinstance(manifest, dict)
        and manifest.get("domain") == LEGACY_DOMAIN
        and manifest.get("name") == LEGACY_NAME
    )


def delete_legacy_folder(folder: Path) -> bool:
    """Delete the 1.x folder; return whether it is gone. Runs in the executor.

    The folder is checked once more right before it goes, so that nothing but
    this integration's own old version is ever deleted.
    """
    if not _holds_legacy_version(folder):
        return not folder.exists()
    try:
        shutil.rmtree(folder)
    except OSError as err:
        _LOGGER.warning("Could not delete %s: %s", folder, err)
        return False
    return True


async def async_check_legacy_folder(hass: HomeAssistant) -> None:
    """Raise the repair issue for the 1.x folder, or clear it.

    The issue is raised once nothing of this integration's is left under the
    old domain, because until then the old version's code may still be
    running an entry.
    """
    folder = None
    if not async_legacy_entries(hass):
        folder = await async_legacy_folder(hass)
    if folder is None:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_LEGACY_FOLDER)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_LEGACY_FOLDER,
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_LEGACY_FOLDER,
        translation_placeholders={"folder": str(folder)},
    )


@callback
def async_watch_legacy_entries(hass: HomeAssistant) -> None:
    """Look at the 1.x folder again each time a 1.x entry is deleted.

    Otherwise that is done when an entry of this integration is set up. An
    old entry the takeover leaves where it is, one the user had disabled,
    holds the repair up, and the user deletes it while Home Assistant runs.
    The repair then comes up at once, not at the next restart.
    """

    async def _entry_changed(change: ConfigEntryChange, entry: ConfigEntry) -> None:
        if (
            change == ConfigEntryChange.REMOVED
            and entry.domain == LEGACY_DOMAIN
            and _is_ours(entry)
        ):
            await async_check_legacy_folder(hass)

    async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, _entry_changed)
