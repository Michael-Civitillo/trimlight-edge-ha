"""Tests for handing an entry over to the integration's next domain.

From 2.0.0 the integration's domain is ``trimlight_edge``. HACS installs that
version next to this one instead of over it, so it is this version that has
to start the move. These tests install a stand-in for 2.0.0 and check what
this version hands it, when, and that the stand-in is able to take the entry
over from there.
"""

import asyncio
import inspect
from contextlib import ExitStack
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import (
    SOURCE_IMPORT,
    ConfigEntryDisabler,
    ConfigEntryState,
    ConfigFlow,
)
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockModule,
    async_fire_time_changed,
    mock_config_flow,
    mock_integration,
    mock_platform,
)

from custom_components.trimlight.const import (
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    DOMAIN,
    SUCCESSOR_DOMAIN,
)

from .conftest import MOCK_COORDINATOR_DATA, MOCK_DEVICE_ID

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

CLIENT_ID = "0123456789abcdef9c1d"
CLIENT_SECRET = "s3cret"
ENTITY_ID = "light.front_house"

_POLL = "custom_components.trimlight.coordinator.TrimlightCoordinator._async_update_data"


@pytest.fixture
def cloud(mock_api):
    """Stand in for the Trimlight cloud; yields the patched poll."""
    with (
        patch("custom_components.trimlight.TrimlightApi", return_value=mock_api),
        patch(
            "custom_components.trimlight.async_get_clientsession",
            return_value=MagicMock(),
        ),
        patch(_POLL, return_value=MOCK_COORDINATOR_DATA) as poll,
    ):
        yield poll


@pytest.fixture
def install_successor(hass):
    """Return a function that installs a stand-in for 2.0.0.

    The stand-in's import step records what it was handed and then does what
    ``import_step`` says; left out, it declines. The list of what it was
    handed is returned.
    """
    with ExitStack() as stack:

        def install(
            *,
            built_in=False,
            config_flow=True,
            import_step=None,
            setup_entry=None,
        ) -> list[dict]:
            handed: list[dict] = []

            class SuccessorFlow(ConfigFlow):
                VERSION = 1

                async def async_step_import(self, import_data):
                    handed.append(
                        {"source": self.source, "data": dict(import_data)}
                    )
                    if import_step is None:
                        return self.async_abort(reason="declined")
                    return await import_step(self, import_data)

            mock_integration(
                hass,
                MockModule(
                    SUCCESSOR_DOMAIN,
                    async_setup_entry=setup_entry or AsyncMock(return_value=True),
                    partial_manifest={"config_flow": config_flow},
                ),
                built_in=built_in,
            )
            mock_platform(hass, f"{SUCCESSOR_DOMAIN}.config_flow", None)
            stack.enter_context(mock_config_flow(SUCCESSOR_DOMAIN, SuccessorFlow))
            return handed

        yield install


def _add_entry(hass) -> MockConfigEntry:
    """Add a Trimlight entry without setting it up."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Roof lights",
        data={CONF_CLIENT_ID: CLIENT_ID, CONF_CLIENT_SECRET: CLIENT_SECRET},
        unique_id=CLIENT_ID,
    )
    entry.add_to_hass(hass)
    return entry


async def _set_up(hass) -> MockConfigEntry:
    """Add a Trimlight entry and set it up, however that turns out."""
    entry = _add_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _start(hass) -> None:
    """Finish a startup begun with ``CoreState.starting``."""
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()


async def _set_up_until_the_poll(
    hass, cloud
) -> tuple[MockConfigEntry, asyncio.Event]:
    """Start setting an entry up and stop it inside its first poll.

    Returns the entry and the event that lets the poll, and so the setup,
    finish. By the time this returns the hand-over is waiting for the setup.
    """
    reached = asyncio.Event()
    finish = asyncio.Event()

    async def poll(*args):
        reached.set()
        await finish.wait()
        return MOCK_COORDINATOR_DATA

    cloud.side_effect = poll
    entry = _add_entry(hass)
    hass.async_create_task(hass.config_entries.async_setup(entry.entry_id))
    await reached.wait()
    for _ in range(5):
        await asyncio.sleep(0)
    return entry, finish


async def test_nothing_happens_while_the_successor_is_not_installed(hass, cloud):
    """Until 2.0.0 is installed, this version behaves as it always did."""
    with patch.object(
        hass.config_entries.flow,
        "async_init",
        wraps=hass.config_entries.flow.async_init,
    ) as started:
        entry = await _set_up(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(ENTITY_ID).state == "on"
    started.assert_not_called()


async def test_an_installed_successor_is_handed_the_credentials(
    hass, cloud, install_successor
):
    """The successor's import flow gets the Client ID and Secret, once."""
    handed = install_successor()

    await _set_up(hass)

    assert handed == [
        {
            "source": SOURCE_IMPORT,
            "data": {
                CONF_CLIENT_ID: CLIENT_ID,
                CONF_CLIENT_SECRET: CLIENT_SECRET,
            },
        }
    ]


async def test_the_entry_carries_on_when_the_successor_declines(
    hass, cloud, install_successor
):
    """A successor that does not take the entry leaves the lights working."""
    install_successor()

    entry = await _set_up(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(ENTITY_ID).state == "on"
    assert hass.config_entries.async_entries(SUCCESSOR_DOMAIN) == []


async def test_the_entry_carries_on_when_the_successor_fails(
    hass, cloud, install_successor, caplog
):
    """An error inside the successor's flow is logged and goes no further."""

    async def broken(flow, import_data):
        raise RuntimeError("the successor has a bug")

    install_successor(import_step=broken)

    entry = await _set_up(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(ENTITY_ID).state == "on"
    assert "could not take over the Trimlight entry 'Roof lights'" in caplog.text
    # The secret is in what was handed over, so it must not reach the log.
    assert CLIENT_SECRET not in caplog.text


async def test_the_hand_over_waits_for_home_assistant_to_start(
    hass, cloud, install_successor
):
    """During startup nothing is handed over until everything is set up.

    The successor takes over devices and entities, which is simplest for it
    once Home Assistant is running and this entry has settled.
    """
    handed = install_successor()
    hass.set_state(CoreState.starting)

    entry = await _set_up(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert handed == []

    await _start(hass)

    assert len(handed) == 1


async def test_an_entry_unloaded_before_the_start_is_not_handed_over(
    hass, cloud, install_successor
):
    """An entry that was taken down again during startup stays put."""
    handed = install_successor()
    hass.set_state(CoreState.starting)
    entry = await _set_up(hass)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await _start(hass)

    assert handed == []


async def test_an_entry_that_cannot_be_set_up_is_still_handed_over(
    hass, cloud, install_successor
):
    """The move does not depend on this version reaching the cloud.

    The successor may be the only one of the two that still can.
    """
    handed = install_successor()
    cloud.side_effect = UpdateFailed("the cloud is down")

    entry = await _set_up(hass)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert len(handed) == 1

    # Home Assistant tries the setup again and again while the cloud is
    # down. The successor was asked once and is not asked on each of those.
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=2))
    await hass.async_block_till_done()

    assert cloud.await_count == 2
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert len(handed) == 1

    await hass.config_entries.async_unload(entry.entry_id)


async def test_an_entry_refused_during_startup_is_still_handed_over(
    hass, cloud, install_successor
):
    """A rejected secret at startup does not strand the entry.

    Home Assistant does not retry that failure, and it cancels whatever the
    failed setup registered, so the wait for the start must not be among it.
    """
    handed = install_successor()
    cloud.side_effect = ConfigEntryAuthFailed("the secret was rejected")
    hass.set_state(CoreState.starting)

    entry = await _set_up(hass)

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert handed == []

    await _start(hass)

    assert len(handed) == 1


async def test_an_entry_is_offered_once_for_each_run(
    hass, cloud, install_successor
):
    """Reloading an entry the successor declined does not ask it again."""
    handed = install_successor()
    entry = await _set_up(hass)

    for _ in range(2):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert len(handed) == 1


async def test_a_successor_installed_later_is_found_at_the_next_setup(
    hass, cloud, install_successor
):
    """An entry nobody was there to take is offered when somebody is.

    HACS makes a newly installed integration known to Home Assistant without
    a restart, so the successor can turn up while this one is running.
    """
    entry = await _set_up(hass)
    handed = install_successor()

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert len(handed) == 1


async def test_a_successor_that_asks_the_user_first_keeps_its_flow(
    hass, cloud, install_successor, caplog
):
    """A flow the successor leaves open is the user's to finish.

    It is not closed and not reported as a refusal, and a reload does not
    open a second one beside it.
    """

    async def ask(flow, import_data):
        return flow.async_show_form(step_id="import")

    install_successor(import_step=ask)
    entry = await _set_up(hass)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    (flow,) = hass.config_entries.flow.async_progress_by_handler(SUCCESSOR_DOMAIN)
    assert flow["context"]["source"] == SOURCE_IMPORT
    assert "is waiting for the user" in caplog.text
    assert "did not take over" not in caplog.text


async def test_an_entry_removed_while_setting_up_is_not_handed_over(
    hass, cloud, install_successor
):
    """Deleting an account during its setup wins over the hand-over.

    The removal waits for the setup behind the hand-over. An entry handed
    over first would come back under the successor after the user deleted it.
    """
    handed = install_successor()
    entry, finish = await _set_up_until_the_poll(hass, cloud)

    removal = hass.async_create_task(
        hass.config_entries.async_remove(entry.entry_id)
    )
    await asyncio.sleep(0)
    finish.set()
    await removal
    await hass.async_block_till_done()

    assert hass.config_entries.async_entries(DOMAIN) == []
    assert handed == []


async def test_an_entry_disabled_while_setting_up_is_not_handed_over(
    hass, cloud, install_successor
):
    """Disabling an account during its setup wins over the hand-over too.

    Home Assistant marks the entry disabled at once and takes it down after
    the setup, so the mark is what the hand-over can go by.
    """
    handed = install_successor()
    entry, finish = await _set_up_until_the_poll(hass, cloud)

    disabling = hass.async_create_task(
        hass.config_entries.async_set_disabled_by(
            entry.entry_id, ConfigEntryDisabler.USER
        )
    )
    await asyncio.sleep(0)
    finish.set()
    await disabling
    await hass.async_block_till_done()

    assert entry.disabled_by is ConfigEntryDisabler.USER
    assert handed == []


async def test_a_built_in_integration_of_that_name_is_handed_nothing(
    hass, cloud, install_successor
):
    """Only a custom integration can be this one's next version."""
    handed = install_successor(built_in=True)

    entry = await _set_up(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert handed == []


async def test_a_successor_without_a_config_flow_is_handed_nothing(
    hass, cloud, install_successor
):
    """Without a flow there is nothing to hand the credentials to."""
    handed = install_successor(config_flow=False)

    entry = await _set_up(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert handed == []


async def test_the_successor_can_take_the_entry_over(
    hass, cloud, install_successor
):
    """What is handed over, and when, is enough for a full takeover.

    The stand-in does what 2.0.0 has to do: from inside its own setup it
    unloads this entry, moves the device and the entity to its own entry and
    domain, and removes this entry. That only works if this entry has
    finished setting up by then, and if the hand-over survives its own entry
    being unloaded under it.
    """

    async def accept(flow, import_data):
        await flow.async_set_unique_id(import_data[CONF_CLIENT_ID])
        return flow.async_create_entry(title="Roof lights", data=import_data)

    async def take_over(hass, entry):
        (old,) = hass.config_entries.async_entries(DOMAIN)
        assert await hass.config_entries.async_unload(old.entry_id)

        device_registry = dr.async_get(hass)
        devices = dr.async_entries_for_config_entry(device_registry, old.entry_id)

        # Entities first: where a device has one owner, moving the device
        # removes the entities its old owner still has on it.
        entity_registry = er.async_get(hass)
        for entity in er.async_entries_for_config_entry(
            entity_registry, old.entry_id
        ):
            # An unloaded entity leaves an "unavailable" placeholder state,
            # and the registry only moves an entity that has no state.
            hass.states.async_remove(entity.entity_id)
            entity_registry.async_update_entity_platform(
                entity.entity_id,
                SUCCESSOR_DOMAIN,
                new_config_entry_id=entry.entry_id,
            )

        # A device has one owning entry in current Home Assistant and is
        # moved to it; in the release these tests are pinned to it has a set
        # of entries, and the old one drops out when that entry is removed.
        update_device = device_registry.async_update_device
        owner = (
            "new_config_entry_id"
            if "new_config_entry_id" in inspect.signature(update_device).parameters
            else "add_config_entry_id"
        )
        for device in devices:
            update_device(
                device.id,
                new_identifiers={
                    (SUCCESSOR_DOMAIN, device_id)
                    for _, device_id in device.identifiers
                },
                **{owner: entry.entry_id},
            )

        await hass.config_entries.async_remove(old.entry_id)
        return True

    install_successor(import_step=accept, setup_entry=take_over)
    old = await _set_up(hass)

    assert hass.config_entries.async_entries(DOMAIN) == []
    (new,) = hass.config_entries.async_entries(SUCCESSOR_DOMAIN)
    assert new.state is ConfigEntryState.LOADED
    assert new.unique_id == CLIENT_ID
    assert new.entry_id != old.entry_id

    entity = er.async_get(hass).async_get(ENTITY_ID)
    assert entity is not None
    assert entity.platform == SUCCESSOR_DOMAIN
    assert entity.unique_id == MOCK_DEVICE_ID
    assert entity.config_entry_id == new.entry_id

    device = dr.async_get(hass).async_get(entity.device_id)
    assert device.identifiers == {(SUCCESSOR_DOMAIN, MOCK_DEVICE_ID)}
    assert dr.async_entries_for_config_entry(dr.async_get(hass), new.entry_id) == [
        device
    ]
