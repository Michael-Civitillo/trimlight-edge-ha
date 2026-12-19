"""Tests for taking over what the integration's 1.x versions set up.

Up to 1.6.0 the domain was ``trimlight``. An entry made under it cannot be
renamed, so 2.0.0 makes an entry of its own for the account, moves the old
entry's devices and entities to it, and removes the old entry. These tests
build what a 1.x version leaves in Home Assistant (the entry, the device, the
entity, and what a user did to them) and check what is left after.
"""

import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import (
    SOURCE_IMPORT,
    SOURCE_USER,
    ConfigEntryDisabler,
    ConfigEntryState,
    ConfigFlow,
)
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockModule,
    mock_config_flow,
    mock_integration,
    mock_platform,
)

from custom_components.trimlight_edge import takeover
from custom_components.trimlight_edge.const import (
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    DOMAIN,
    LEGACY_DOMAIN,
)
from custom_components.trimlight_edge.repairs import async_create_fix_flow
from custom_components.trimlight_edge.takeover import ISSUE_LEGACY_FOLDER

from .conftest import MOCK_COORDINATOR_DATA, MOCK_DEVICE_ID, MOCK_DEVICE_NAME

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

CLIENT_ID = "0123456789abcdef9c1d"
CLIENT_SECRET = "s3cret"
# The title every version up to 1.4.1 gave an entry, and what it is cut to.
WHOLE_ID_TITLE = f"Trimlight ({CLIENT_ID})"
MASKED_TITLE = "Trimlight (…9c1d)"
OTHER_CLIENT_ID = "fedcba98765432105e6f"
ENTITY_ID = "light.front_house"

_POLL = (
    "custom_components.trimlight_edge.coordinator.TrimlightCoordinator"
    "._async_update_data"
)
_CUSTOM_COMPONENTS = (
    "custom_components.trimlight_edge.takeover.async_get_custom_components"
)


@pytest.fixture
def cloud(mock_api):
    """Stand in for the Trimlight cloud; yields the patched poll."""
    with (
        patch("custom_components.trimlight_edge.TrimlightApi", return_value=mock_api),
        patch(
            "custom_components.trimlight_edge.async_get_clientsession",
            return_value=MagicMock(),
        ),
        patch(_POLL, return_value=MOCK_COORDINATOR_DATA) as poll,
    ):
        yield poll


def _old_entry(hass, client_id=CLIENT_ID, **kwargs) -> MockConfigEntry:
    """Add the entry a 1.x version made for an account."""
    kwargs.setdefault("title", "Roof lights")
    entry = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        data={CONF_CLIENT_ID: client_id, CONF_CLIENT_SECRET: CLIENT_SECRET},
        unique_id=client_id,
        **kwargs,
    )
    entry.add_to_hass(hass)
    return entry


def _old_light(hass, old, device_id=MOCK_DEVICE_ID, name=MOCK_DEVICE_NAME, **kwargs):
    """Register the device and the light a 1.x version made for a controller."""
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=old.entry_id,
        identifiers={(LEGACY_DOMAIN, device_id)},
        name=name,
        manufacturer="Trimlight",
        model="Edge",
    )
    entity = er.async_get(hass).async_get_or_create(
        "light",
        LEGACY_DOMAIN,
        device_id,
        config_entry=old,
        device_id=device.id,
        suggested_object_id=name.lower().replace(" ", "_"),
        **kwargs,
    )
    return device, entity


def _new_entry(hass, client_id=CLIENT_ID, **kwargs) -> MockConfigEntry:
    """Add this version's entry for an account, not yet set up."""
    kwargs.setdefault("title", MASKED_TITLE)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_CLIENT_ID: client_id, CONF_CLIENT_SECRET: CLIENT_SECRET},
        unique_id=client_id,
        **kwargs,
    )
    entry.add_to_hass(hass)
    return entry


async def _set_up(hass, entry) -> None:
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


@pytest.fixture
def install_old_version(hass):
    """Return a function that makes the old domain an installed integration.

    It stands in for a 1.x version that is still running its entry. The
    function returns the stand-in's unload, which answers ``unloads``.
    """

    class OldFlow(ConfigFlow):
        VERSION = 1

    with mock_config_flow(LEGACY_DOMAIN, OldFlow):

        def install(*, unloads=True) -> AsyncMock:
            unload = AsyncMock(return_value=unloads)
            mock_integration(
                hass,
                MockModule(
                    LEGACY_DOMAIN,
                    async_setup_entry=AsyncMock(return_value=True),
                    async_unload_entry=unload,
                ),
                built_in=False,
            )
            mock_platform(hass, f"{LEGACY_DOMAIN}.config_flow", None)
            return unload

        yield install


def _lights(hass) -> list[str]:
    return sorted(
        entity.entity_id
        for entity in er.async_get(hass).entities.values()
        if entity.domain == "light"
    )


# --------------------------------------------------------------------------- #
# The takeover                                                                 #
# --------------------------------------------------------------------------- #


async def test_the_old_entry_becomes_the_new_ones(hass, cloud):
    """Setting the new entry up moves the device and the light and keeps them.

    The light is the same registry entry afterwards, which is what keeps its
    entity id, its history and everything set on it.
    """
    old = _old_entry(hass)
    old_device, old_entity = _old_light(hass, old)
    new = _new_entry(hass)

    await _set_up(hass, new)

    assert new.state is ConfigEntryState.LOADED
    assert hass.config_entries.async_entries(LEGACY_DOMAIN) == []

    entity = er.async_get(hass).async_get(ENTITY_ID)
    assert entity.id == old_entity.id
    assert entity.platform == DOMAIN
    assert entity.unique_id == MOCK_DEVICE_ID
    assert entity.config_entry_id == new.entry_id
    assert entity.device_id == old_device.id
    # One light, not the old one and a new one beside it.
    assert _lights(hass) == [ENTITY_ID]
    assert hass.states.get(ENTITY_ID).state == "on"

    device_registry = dr.async_get(hass)
    device = device_registry.async_get(old_device.id)
    assert device.identifiers == {(DOMAIN, MOCK_DEVICE_ID)}
    assert dr.async_entries_for_config_entry(device_registry, new.entry_id) == [
        device
    ]
    assert len(device_registry.devices) == 1


async def test_what_the_user_set_on_the_light_and_the_device_is_kept(hass, cloud):
    """Names, areas, icons and a user's choice to disable a light survive."""
    old = _old_entry(hass)
    device, entity = _old_light(hass, old)
    _, spare = _old_light(hass, old, device_id="device_spare", name="Garage")
    dr.async_get(hass).async_update_device(
        device.id, name_by_user="The roof", area_id="outside"
    )
    entity_registry = er.async_get(hass)
    entity_registry.async_update_entity(
        entity.entity_id, name="Roof line", icon="mdi:string-lights"
    )
    entity_registry.async_update_entity(
        spare.entity_id, disabled_by=er.RegistryEntryDisabler.USER
    )

    await _set_up(hass, _new_entry(hass))

    device = dr.async_get(hass).async_get(device.id)
    assert device.name_by_user == "The roof"
    assert device.area_id == "outside"
    entity = entity_registry.async_get(ENTITY_ID)
    assert entity.name == "Roof line"
    assert entity.icon == "mdi:string-lights"
    spare = entity_registry.async_get(spare.entity_id)
    assert spare.platform == DOMAIN
    assert spare.disabled_by is er.RegistryEntryDisabler.USER


async def test_the_entrys_own_settings_come_along(hass, cloud):
    """The new entry gets the old one's title and its system options."""
    _old_entry(hass, title="Roof lights", pref_disable_new_entities=True)
    new = _new_entry(hass)

    await _set_up(hass, new)

    assert new.title == "Roof lights"
    assert new.pref_disable_new_entities is True


async def test_an_old_title_holding_the_whole_client_id_is_shortened(
    hass, cloud, caplog
):
    """A title from before titles were masked is masked on the way over.

    It is not written to the log as it was, either.
    """
    caplog.set_level(logging.INFO)
    _old_light(hass, _old_entry(hass, title=WHOLE_ID_TITLE))
    new = _new_entry(hass)

    await _set_up(hass, new)

    assert new.title == MASKED_TITLE
    assert f"Took over the Trimlight entry '{MASKED_TITLE}'" in caplog.text
    assert CLIENT_ID not in caplog.text


async def test_the_reason_for_waiting_does_not_carry_the_client_id(
    hass, cloud, caplog, install_old_version
):
    """Home Assistant logs why a setup was put off, with the entry's title.

    Its own message for an entry that cannot be unloaded holds that entry's
    title, so that message is not passed on.
    """
    caplog.set_level(logging.DEBUG)
    install_old_version(unloads=False)
    old = _old_entry(hass, title=WHOLE_ID_TITLE)
    _old_light(hass, old)
    await _set_up(hass, old)
    new = _new_entry(hass)
    caplog.clear()

    # The old version says no to the unload.
    await _set_up(hass, new)
    assert new.state is ConfigEntryState.SETUP_RETRY
    assert f"'{MASKED_TITLE}' from version 1.x did not unload" in caplog.text

    # Home Assistant refuses it: the old entry is in the middle of its setup.
    old.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    await hass.config_entries.async_reload(new.entry_id)
    await hass.async_block_till_done()
    assert new.state is ConfigEntryState.SETUP_RETRY
    assert "cannot be unloaded while it is in the state 'setup_in_progress'" in (
        caplog.text
    )

    # And while Home Assistant starts, nothing is tried at all.
    hass.set_state(CoreState.starting)
    await hass.config_entries.async_reload(new.entry_id)
    await hass.async_block_till_done()
    assert f"taking over the Trimlight entry '{MASKED_TITLE}'" in caplog.text

    assert CLIENT_ID not in caplog.text
    assert hass.config_entries.async_entries(LEGACY_DOMAIN) == [old]

    hass.set_state(CoreState.running)
    old.mock_state(hass, ConfigEntryState.LOADED)
    await hass.config_entries.async_unload(new.entry_id)


async def test_an_old_entry_that_is_loaded_is_unloaded_first(
    hass, cloud, install_old_version
):
    """The old version's lights are taken down before they are moved."""
    unload = install_old_version()
    old = _old_entry(hass)
    _old_light(hass, old)
    await _set_up(hass, old)
    assert old.state is ConfigEntryState.LOADED
    # What a loaded light of the old version has in the state machine.
    hass.states.async_set(ENTITY_ID, "off")

    new = _new_entry(hass)
    await _set_up(hass, new)

    unload.assert_awaited_once()
    assert hass.config_entries.async_entries(LEGACY_DOMAIN) == []
    assert er.async_get(hass).async_get(ENTITY_ID).platform == DOMAIN
    assert _lights(hass) == [ENTITY_ID]
    assert hass.states.get(ENTITY_ID).state == "on"


async def test_an_old_entry_that_does_not_unload_puts_the_setup_off(
    hass, cloud, install_old_version
):
    """Nothing is moved and no second light is added; the setup is retried."""
    install_old_version(unloads=False)
    old = _old_entry(hass)
    _old_light(hass, old)
    await _set_up(hass, old)
    assert old.state is ConfigEntryState.LOADED

    new = _new_entry(hass)
    await _set_up(hass, new)

    assert new.state is ConfigEntryState.SETUP_RETRY
    assert hass.config_entries.async_entries(LEGACY_DOMAIN) == [old]
    assert er.async_get(hass).async_get(ENTITY_ID).platform == LEGACY_DOMAIN
    assert _lights(hass) == [ENTITY_ID]
    cloud.assert_not_awaited()

    await hass.config_entries.async_unload(new.entry_id)


async def test_during_startup_the_takeover_waits_for_the_start(hass, cloud):
    """While Home Assistant starts, the old entry may still be setting up.

    The new entry waits, and Home Assistant sets it up again once started.
    """
    old = _old_entry(hass)
    _old_light(hass, old)
    new = _new_entry(hass)
    hass.set_state(CoreState.starting)

    await _set_up(hass, new)

    assert new.state is ConfigEntryState.SETUP_RETRY
    assert hass.config_entries.async_entries(LEGACY_DOMAIN) == [old]
    assert er.async_get(hass).async_get(ENTITY_ID).platform == LEGACY_DOMAIN

    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    # The setup Home Assistant starts again runs as a background task.
    await hass.async_block_till_done(wait_background_tasks=True)

    assert new.state is ConfigEntryState.LOADED
    assert hass.config_entries.async_entries(LEGACY_DOMAIN) == []
    assert er.async_get(hass).async_get(ENTITY_ID).platform == DOMAIN
    assert _lights(hass) == [ENTITY_ID]


async def test_the_takeover_does_not_wait_for_the_cloud(hass, cloud):
    """With the cloud down the move is made all the same.

    Otherwise two entries for one account would be asking the cloud at once.
    """
    old = _old_entry(hass)
    _old_light(hass, old)
    cloud.side_effect = TimeoutError
    new = _new_entry(hass)

    await _set_up(hass, new)

    assert new.state is ConfigEntryState.SETUP_RETRY
    assert hass.config_entries.async_entries(LEGACY_DOMAIN) == []
    assert er.async_get(hass).async_get(ENTITY_ID).platform == DOMAIN

    await hass.config_entries.async_unload(new.entry_id)


async def test_a_light_moved_with_the_cloud_down_shows_as_unavailable(hass, cloud):
    """Until the setup gets through, the moved light is there, unavailable.

    That is what it was under the old version when that could not be set up.
    A light with no state at all shows as missing on a dashboard, and an
    automation that looks at it finds nothing.
    """
    old = _old_entry(hass)
    _, entity = _old_light(hass, old)
    _, spare = _old_light(hass, old, device_id="device_spare", name="Garage")
    er.async_get(hass).async_update_entity(
        entity.entity_id, name="Roof line", icon="mdi:string-lights"
    )
    er.async_get(hass).async_update_entity(
        spare.entity_id, disabled_by=er.RegistryEntryDisabler.USER
    )
    hass.states.async_set(ENTITY_ID, "unavailable", {"restored": True})
    cloud.side_effect = TimeoutError
    new = _new_entry(hass)

    await _set_up(hass, new)

    assert new.state is ConfigEntryState.SETUP_RETRY
    state = hass.states.get(ENTITY_ID)
    assert state.state == "unavailable"
    assert state.attributes["friendly_name"] == "Roof line"
    assert state.attributes["icon"] == "mdi:string-lights"
    # A light the user disabled has no state, before or after.
    assert hass.states.get(spare.entity_id) is None

    # When the cloud answers again, the light the setup adds takes its place.
    cloud.side_effect = None
    await hass.config_entries.async_reload(new.entry_id)
    await hass.async_block_till_done()

    assert new.state is ConfigEntryState.LOADED
    assert hass.states.get(ENTITY_ID).state == "on"
    assert "restored" not in hass.states.get(ENTITY_ID).attributes
    assert _lights(hass) == [ENTITY_ID, spare.entity_id]


async def test_an_old_entry_that_was_disabled_comes_back_enabled(hass, cloud):
    """What was disabled along with its entry is enabled with the new one.

    The user asked for the account under this version by adding it. A light
    they had disabled themselves stays disabled.
    """
    old = _old_entry(hass, disabled_by=ConfigEntryDisabler.USER)
    device, entity = _old_light(hass, old)
    _, spare = _old_light(hass, old, device_id="device_spare", name="Garage")
    dr.async_get(hass).async_update_device(
        device.id, disabled_by=dr.DeviceEntryDisabler.CONFIG_ENTRY
    )
    entity_registry = er.async_get(hass)
    entity_registry.async_update_entity(
        entity.entity_id, disabled_by=er.RegistryEntryDisabler.CONFIG_ENTRY
    )
    entity_registry.async_update_entity(
        spare.entity_id, disabled_by=er.RegistryEntryDisabler.USER
    )

    await _set_up(hass, _new_entry(hass))

    assert hass.config_entries.async_entries(LEGACY_DOMAIN) == []
    assert dr.async_get(hass).async_get(device.id).disabled_by is None
    assert entity_registry.async_get(ENTITY_ID).disabled_by is None
    assert (
        entity_registry.async_get(spare.entity_id).disabled_by
        is er.RegistryEntryDisabler.USER
    )
    assert hass.states.get(ENTITY_ID).state == "on"


async def test_only_the_same_account_is_taken_over(hass, cloud):
    """An old entry for another account waits for its own new entry."""
    old = _old_entry(hass)
    _old_light(hass, old)
    other = _old_entry(hass, OTHER_CLIENT_ID, title="Cabin")
    _, other_light = _old_light(hass, other, device_id="device_cabin", name="Cabin")

    await _set_up(hass, _new_entry(hass))

    assert hass.config_entries.async_entries(LEGACY_DOMAIN) == [other]
    kept = er.async_get(hass).async_get(other_light.entity_id)
    assert kept.platform == LEGACY_DOMAIN
    assert kept.config_entry_id == other.entry_id


async def test_the_built_in_integrations_entries_are_left_alone(hass, cloud):
    """The old domain is Home Assistant's own Trimlight integration's now.

    An entry of that one, for an Edge Pro, is not this integration's to take
    even if nothing else tells them apart but what they hold.
    """
    builtin = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        title="Edge Pro",
        data={"host": "192.0.2.7", "did": CLIENT_ID, "mac": "aa:bb:cc:dd:ee:ff"},
        unique_id=CLIENT_ID,
    )
    builtin.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=builtin.entry_id,
        identifiers={(LEGACY_DOMAIN, CLIENT_ID)},
        name="Edge Pro",
    )
    entity = er.async_get(hass).async_get_or_create(
        "light", LEGACY_DOMAIN, CLIENT_ID, config_entry=builtin, device_id=device.id
    )
    new = _new_entry(hass)

    await _set_up(hass, new)

    assert new.state is ConfigEntryState.LOADED
    assert hass.config_entries.async_entries(LEGACY_DOMAIN) == [builtin]
    assert er.async_get(hass).async_get(entity.entity_id).platform == LEGACY_DOMAIN
    assert dr.async_get(hass).async_get(device.id).identifiers == {
        (LEGACY_DOMAIN, CLIENT_ID)
    }


async def test_a_light_this_version_already_has_is_not_moved_onto_it(hass, cloud):
    """An old light is dropped when this domain has one for the controller.

    That is left from an earlier setup of this version beside the old one.
    The light that exists here keeps its place.
    """
    old = _old_entry(hass)
    _, old_entity = _old_light(hass, old)
    new = _new_entry(hass)
    here = er.async_get(hass).async_get_or_create(
        "light", DOMAIN, MOCK_DEVICE_ID, config_entry=new
    )

    await _set_up(hass, new)

    assert new.state is ConfigEntryState.LOADED
    entity_registry = er.async_get(hass)
    assert entity_registry.async_get(old_entity.entity_id) is None
    assert entity_registry.async_get(here.entity_id).platform == DOMAIN
    assert _lights(hass) == [here.entity_id]


async def test_a_controller_this_version_already_has_keeps_its_device(hass, cloud):
    """The same, with the device this version made for the controller.

    Both versions ran side by side for a while: the account was typed in
    here, and later set up again with the old one. The old one's device and
    light go with its entry, and what this version has is left as it is.
    """
    old = _old_entry(hass)
    old_device, old_entity = _old_light(hass, old)
    new = _new_entry(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=new.entry_id,
        identifiers={(DOMAIN, MOCK_DEVICE_ID)},
        name=MOCK_DEVICE_NAME,
    )
    here = er.async_get(hass).async_get_or_create(
        "light", DOMAIN, MOCK_DEVICE_ID, config_entry=new, device_id=device.id
    )
    dr.async_get(hass).async_update_device(device.id, name_by_user="The roof")

    await _set_up(hass, new)

    assert new.state is ConfigEntryState.LOADED
    assert hass.config_entries.async_entries(LEGACY_DOMAIN) == []
    device_registry = dr.async_get(hass)
    assert device_registry.async_get(old_device.id) is None
    assert dr.async_entries_for_config_entry(device_registry, new.entry_id) == [
        device_registry.async_get(device.id)
    ]
    assert len(device_registry.devices) == 1
    assert device_registry.async_get(device.id).name_by_user == "The roof"
    assert er.async_get(hass).async_get(old_entity.entity_id) is None
    assert er.async_get(hass).async_get(here.entity_id).id == here.id
    assert _lights(hass) == [here.entity_id]
    assert hass.states.get(here.entity_id).state == "on"


async def test_a_light_the_registry_will_not_move_is_added_afresh(
    hass, cloud, caplog
):
    """One light that cannot be moved does not stop the takeover.

    It goes with the old entry and the setup adds it again, so the account
    still ends up with one entry and one light.
    """
    old = _old_entry(hass)
    _, entity = _old_light(hass, old)
    new = _new_entry(hass)

    with patch.object(
        er.EntityRegistry,
        "async_update_entity_platform",
        side_effect=ValueError("not now"),
    ):
        await _set_up(hass, new)

    assert new.state is ConfigEntryState.LOADED
    assert hass.config_entries.async_entries(LEGACY_DOMAIN) == []
    assert f"Could not take over {ENTITY_ID} (not now)" in caplog.text
    light = er.async_get(hass).async_get(ENTITY_ID)
    assert light.platform == DOMAIN
    assert light.id != entity.id
    assert _lights(hass) == [ENTITY_ID]
    assert hass.states.get(ENTITY_ID).state == "on"
    assert len(dr.async_get(hass).devices) == 1


async def test_an_account_with_nothing_to_take_over_sets_up_as_ever(hass, cloud):
    """A fresh install has no old entry, and none is looked for twice."""
    new = _new_entry(hass)

    await _set_up(hass, new)

    assert new.state is ConfigEntryState.LOADED
    assert er.async_get(hass).async_get(ENTITY_ID).platform == DOMAIN
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_LEGACY_FOLDER) is None


# --------------------------------------------------------------------------- #
# The config flow: the move offered by hand, and the import 1.6.0 starts       #
# --------------------------------------------------------------------------- #


async def test_adding_the_integration_offers_to_move_an_old_setup(hass, cloud):
    """With a 1.x entry there, the flow asks to move it and not for credentials."""
    old = _old_entry(hass, title="Roof lights")
    _old_light(hass, old)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "move"
    assert result["description_placeholders"] == {"accounts": "Roof lights"}

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Roof lights"
    assert result["data"] == {
        CONF_CLIENT_ID: CLIENT_ID,
        CONF_CLIENT_SECRET: CLIENT_SECRET,
    }
    (new,) = hass.config_entries.async_entries(DOMAIN)
    assert new.unique_id == CLIENT_ID
    assert new.state is ConfigEntryState.LOADED
    assert hass.config_entries.async_entries(LEGACY_DOMAIN) == []
    assert er.async_get(hass).async_get(ENTITY_ID).platform == DOMAIN
    # The move asks the cloud nothing; the first poll is the setup's.
    assert cloud.await_count == 1


async def test_the_move_does_not_show_or_keep_a_whole_client_id(hass, cloud):
    """An entry from 1.4.1 or older is named by its Client ID's last four."""
    _old_light(hass, _old_entry(hass, title=WHOLE_ID_TITLE))

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["description_placeholders"] == {"accounts": MASKED_TITLE}

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()

    assert result["title"] == MASKED_TITLE
    (new,) = hass.config_entries.async_entries(DOMAIN)
    assert new.title == MASKED_TITLE


async def test_every_old_account_is_moved_in_one_go(hass, cloud):
    """One confirmation moves all the accounts a 1.x version had set up."""
    _old_light(hass, _old_entry(hass, title="Roof lights"))
    _old_light(
        hass,
        _old_entry(hass, OTHER_CLIENT_ID, title="Cabin"),
        device_id="device_cabin",
        name="Cabin",
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["description_placeholders"] == {"accounts": "Roof lights, Cabin"}
    await hass.config_entries.flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()

    assert hass.config_entries.async_entries(LEGACY_DOMAIN) == []
    assert {
        (entry.title, entry.unique_id)
        for entry in hass.config_entries.async_entries(DOMAIN)
    } == {("Roof lights", CLIENT_ID), ("Cabin", OTHER_CLIENT_ID)}
    assert hass.config_entries.flow.async_progress() == []


async def test_without_an_old_setup_the_flow_asks_for_credentials(hass, cloud):
    """A fresh install goes straight to the form it always had."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"


async def test_an_old_entry_the_user_disabled_is_not_offered(hass, cloud):
    """Moving it would switch back on what the user switched off."""
    _old_entry(hass, disabled_by=ConfigEntryDisabler.USER)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )

    assert result["step_id"] == "user"


async def test_the_built_in_integrations_entry_is_not_offered(hass, cloud):
    """An Edge Pro set up with Home Assistant's own integration is not ours."""
    MockConfigEntry(
        domain=LEGACY_DOMAIN, data={"host": "192.0.2.7"}, unique_id="did"
    ).add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )

    assert result["step_id"] == "user"


async def test_the_import_1_6_0_starts_makes_the_entry_and_takes_over(hass, cloud):
    """What 1.6.0 hands over is all it takes: no form, no question."""
    old = _old_entry(hass, title="Roof lights")
    _old_light(hass, old)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_IMPORT},
        data={CONF_CLIENT_ID: CLIENT_ID, CONF_CLIENT_SECRET: CLIENT_SECRET},
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Roof lights"
    (new,) = hass.config_entries.async_entries(DOMAIN)
    assert new.state is ConfigEntryState.LOADED
    assert hass.config_entries.async_entries(LEGACY_DOMAIN) == []
    assert _lights(hass) == [ENTITY_ID]


async def test_an_import_does_not_keep_a_whole_client_id_as_the_title(hass, cloud):
    """1.6.0 can be running an entry that 1.4.1 or older titled."""
    _old_light(hass, _old_entry(hass, title=WHOLE_ID_TITLE))

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_IMPORT},
        data={CONF_CLIENT_ID: CLIENT_ID, CONF_CLIENT_SECRET: CLIENT_SECRET},
    )
    await hass.async_block_till_done()

    assert result["title"] == MASKED_TITLE
    (new,) = hass.config_entries.async_entries(DOMAIN)
    assert new.title == MASKED_TITLE


async def test_an_import_for_an_account_already_here_is_turned_down(hass, cloud):
    """1.6.0 offers again at the next restart if its entry is still there."""
    await _set_up(hass, _new_entry(hass))

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_IMPORT},
        data={CONF_CLIENT_ID: CLIENT_ID, CONF_CLIENT_SECRET: CLIENT_SECRET},
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_an_import_with_no_old_entry_gets_the_usual_title(hass, cloud):
    """The title of a new entry never carries the whole Client ID."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_IMPORT},
        data={CONF_CLIENT_ID: CLIENT_ID, CONF_CLIENT_SECRET: CLIENT_SECRET},
    )
    await hass.async_block_till_done()

    assert result["title"] == "Trimlight (…9c1d)"


async def test_typing_the_credentials_in_takes_the_old_entry_over_too(
    hass, cloud, mock_api
):
    """However the new entry is made, setting it up is what takes over.

    A disabled old entry is not offered, so its account is added by hand.
    """
    old = _old_entry(hass, title="Roof lights", disabled_by=ConfigEntryDisabler.USER)
    _old_light(hass, old)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    with (
        patch(
            "custom_components.trimlight_edge.config_flow.TrimlightApi",
            return_value=mock_api,
        ),
        patch(
            "custom_components.trimlight_edge.config_flow.async_get_clientsession",
            return_value=MagicMock(),
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_CLIENT_ID: CLIENT_ID, CONF_CLIENT_SECRET: CLIENT_SECRET},
        )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    (new,) = hass.config_entries.async_entries(DOMAIN)
    assert new.title == "Roof lights"
    assert hass.config_entries.async_entries(LEGACY_DOMAIN) == []
    assert _lights(hass) == [ENTITY_ID]


# --------------------------------------------------------------------------- #
# The folder of the 1.x versions                                               #
# --------------------------------------------------------------------------- #


@pytest.fixture
def old_folder(tmp_path):
    """The folder HACS leaves behind, with a 1.x version in it."""
    folder = tmp_path / "custom_components" / LEGACY_DOMAIN
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text(
        json.dumps(
            {"domain": LEGACY_DOMAIN, "name": "Trimlight Edge", "version": "1.6.0"}
        )
    )
    (folder / "__init__.py").write_text("")
    (folder / "translations").mkdir()
    (folder / "translations" / "en.json").write_text("{}")
    return folder


def _installed(folder, name="Trimlight Edge"):
    """Have Home Assistant list a custom integration under the old domain."""
    listing = {LEGACY_DOMAIN: SimpleNamespace(name=name, file_path=folder)}
    return patch(_CUSTOM_COMPONENTS, AsyncMock(return_value=listing))


def _folder_issue(hass):
    return ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_LEGACY_FOLDER)


async def test_the_leftover_folder_is_pointed_out_after_the_takeover(
    hass, cloud, old_folder
):
    """Once the old entry is gone, a repair offers to delete the old folder."""
    _old_light(hass, _old_entry(hass))

    with _installed(old_folder):
        await _set_up(hass, _new_entry(hass))

    issue = _folder_issue(hass)
    assert issue is not None
    assert issue.is_fixable
    assert issue.translation_placeholders == {"folder": str(old_folder)}


async def test_the_folder_is_not_pointed_out_while_it_is_still_in_use(
    hass, cloud, old_folder
):
    """With another account still on the old version, the folder has a job."""
    _old_entry(hass)
    _old_entry(hass, OTHER_CLIENT_ID, title="Cabin")

    with _installed(old_folder):
        await _set_up(hass, _new_entry(hass))

    assert _folder_issue(hass) is None


async def test_deleting_the_last_old_entry_brings_the_repair_up_at_once(
    hass, cloud, old_folder
):
    """Old entries the takeover leaves alone hold the repair up until they go.

    Here two accounts were disabled on the old version, so neither is moved.
    The repair comes up as soon as the user has deleted both, not at the
    next restart.
    """
    _old_light(hass, _old_entry(hass))
    cabin = _old_entry(
        hass, OTHER_CLIENT_ID, title="Cabin", disabled_by=ConfigEntryDisabler.USER
    )
    shed = _old_entry(
        hass, "00112233445566778899", title="Shed", disabled_by=ConfigEntryDisabler.USER
    )

    with _installed(old_folder):
        await _set_up(hass, _new_entry(hass))
        assert _folder_issue(hass) is None

        await hass.config_entries.async_remove(cabin.entry_id)
        await hass.async_block_till_done()
        assert _folder_issue(hass) is None

        await hass.config_entries.async_remove(shed.entry_id)
        await hass.async_block_till_done()

    issue = _folder_issue(hass)
    assert issue is not None
    assert issue.translation_placeholders == {"folder": str(old_folder)}


async def test_deleting_the_built_in_integrations_entry_checks_nothing(
    hass, cloud, old_folder
):
    """An Edge Pro entry of Home Assistant's own integration is not a 1.x one."""
    _old_entry(hass, OTHER_CLIENT_ID, disabled_by=ConfigEntryDisabler.USER)
    edge_pro = MockConfigEntry(
        domain=LEGACY_DOMAIN, data={"host": "192.0.2.10", "did": "1", "mac": "aa"}
    )
    edge_pro.add_to_hass(hass)

    with (
        _installed(old_folder),
        patch.object(
            takeover,
            "async_check_legacy_folder",
            wraps=takeover.async_check_legacy_folder,
        ) as check,
    ):
        await _set_up(hass, _new_entry(hass))
        check.reset_mock()

        await hass.config_entries.async_remove(edge_pro.entry_id)
        await hass.async_block_till_done()

    check.assert_not_called()
    assert _folder_issue(hass) is None


async def test_something_elses_folder_is_not_pointed_out(hass, cloud, old_folder):
    """A custom integration of that name that is not this one is not ours."""
    (old_folder / "manifest.json").write_text(
        json.dumps({"domain": LEGACY_DOMAIN, "name": "Trimlight"})
    )

    with _installed(old_folder, name="Trimlight"):
        await _set_up(hass, _new_entry(hass))

    assert _folder_issue(hass) is None


async def test_the_issue_goes_once_the_folder_is_gone(hass, cloud, old_folder):
    """Deleted by hand, the folder stops being mentioned at the next setup.

    Home Assistant still lists the integration until it restarts.
    """
    new = _new_entry(hass)
    with _installed(old_folder):
        await _set_up(hass, new)
        assert _folder_issue(hass) is not None

        for path in sorted(old_folder.rglob("*"), reverse=True):
            path.rmdir() if path.is_dir() else path.unlink()
        old_folder.rmdir()
        assert await hass.config_entries.async_reload(new.entry_id)
        await hass.async_block_till_done()

    assert _folder_issue(hass) is None


async def _fix_flow(hass):
    flow = await async_create_fix_flow(hass, ISSUE_LEGACY_FOLDER, None)
    flow.hass = hass
    return flow


async def test_the_repair_deletes_the_folder_when_confirmed(hass, old_folder):
    """Nothing is deleted before the user submits."""
    with _installed(old_folder):
        flow = await _fix_flow(hass)

        result = await flow.async_step_init()
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "confirm"
        assert result["description_placeholders"] == {"folder": str(old_folder)}
        assert old_folder.is_dir()

        result = await flow.async_step_confirm({})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert not old_folder.exists()
    assert old_folder.parent.is_dir()


async def test_the_repair_says_so_when_the_folder_will_not_go(hass, old_folder):
    """A folder that cannot be deleted is left to the user, with a message."""
    with (
        _installed(old_folder),
        patch(
            "custom_components.trimlight_edge.takeover.shutil.rmtree",
            side_effect=PermissionError("read-only"),
        ),
    ):
        flow = await _fix_flow(hass)
        result = await flow.async_step_confirm({})

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_delete"}
    assert old_folder.is_dir()


async def test_the_repair_has_nothing_to_do_when_the_folder_is_gone(hass, tmp_path):
    """Opened after the folder was deleted by hand, the repair just closes."""
    with _installed(tmp_path / "custom_components" / LEGACY_DOMAIN):
        flow = await _fix_flow(hass)
        result = await flow.async_step_init()

    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_the_repair_leaves_a_folder_that_is_in_use_again(
    hass, cloud, old_folder
):
    """The repair can be opened long after it was raised.

    An account set up with the old version since then runs from the folder.
    """
    with _installed(old_folder):
        await _set_up(hass, _new_entry(hass))
        assert _folder_issue(hass) is not None
        _old_entry(hass, OTHER_CLIENT_ID, title="Cabin")

        flow = await _fix_flow(hass)
        result = await flow.async_step_init()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "still_in_use"
    assert old_folder.is_dir()
    # Not offered again until that account has moved too.
    assert _folder_issue(hass) is None


async def test_the_repair_checks_for_use_again_before_it_deletes(hass, old_folder):
    """Here the old version gets an account between the question and the answer."""
    with _installed(old_folder):
        flow = await _fix_flow(hass)
        result = await flow.async_step_init()
        assert result["type"] is FlowResultType.FORM
        _old_entry(hass)

        result = await flow.async_step_confirm({})

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "still_in_use"
    assert (old_folder / "manifest.json").is_file()


async def test_the_built_in_integrations_entry_does_not_hold_the_repair_up(
    hass, old_folder
):
    """An Edge Pro entry is not this integration's, and does not use the folder.

    (It cannot be set up while the folder is there; deleting it is the cure.)
    """
    MockConfigEntry(
        domain=LEGACY_DOMAIN, data={"host": "192.0.2.10", "did": "1", "mac": "aa"}
    ).add_to_hass(hass)

    with _installed(old_folder):
        flow = await _fix_flow(hass)
        result = await flow.async_step_confirm({})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert not old_folder.exists()


def test_only_the_old_versions_own_folder_is_ever_deleted(tmp_path, old_folder):
    """The check made in the instant before the folder goes."""
    # The real thing goes.
    assert takeover.delete_legacy_folder(old_folder) is True
    assert not old_folder.exists()
    # Gone already: nothing to do, and that counts as done.
    assert takeover.delete_legacy_folder(old_folder) is True

    # The right content under another name, or outside custom_components.
    manifest = json.dumps({"domain": LEGACY_DOMAIN, "name": "Trimlight Edge"})
    for folder in (
        tmp_path / "custom_components" / "trimlight_backup",
        tmp_path / "elsewhere" / LEGACY_DOMAIN,
    ):
        folder.mkdir(parents=True)
        (folder / "manifest.json").write_text(manifest)
        assert takeover.delete_legacy_folder(folder) is False
        assert (folder / "manifest.json").is_file()

    # The right place with something else in it, or nothing readable.
    for content in (
        json.dumps({"domain": "other", "name": "Trimlight Edge"}),
        json.dumps({"domain": LEGACY_DOMAIN, "name": "Trimlight"}),
        json.dumps(["not", "a", "manifest"]),
        "{ not json",
    ):
        old_folder.mkdir()
        (old_folder / "manifest.json").write_text(content)
        assert takeover.delete_legacy_folder(old_folder) is False
        assert (old_folder / "manifest.json").is_file()
        (old_folder / "manifest.json").unlink()
        old_folder.rmdir()

    # No manifest at all.
    old_folder.mkdir()
    (old_folder / "keep.txt").write_text("mine")
    assert takeover.delete_legacy_folder(old_folder) is False
    assert (old_folder / "keep.txt").is_file()


async def test_the_repair_never_deletes_another_integrations_folder(
    hass, old_folder
):
    """What sits in the folder is checked again right before it is deleted.

    Here the old version is replaced by something else between the question
    and the answer.
    """
    with _installed(old_folder):
        flow = await _fix_flow(hass)
        await flow.async_step_init()
        (old_folder / "manifest.json").write_text(
            json.dumps({"domain": LEGACY_DOMAIN, "name": "Trimlight"})
        )
        result = await flow.async_step_confirm({})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert old_folder.is_dir()
