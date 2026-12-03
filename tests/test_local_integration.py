"""The light entity driven over the local network, end to end.

A real config entry, the real local client and the real light entity, talking
to the simulated controller over a loopback socket. What is asserted is what
ends up on the controller.
"""

from unittest.mock import patch

import pytest
from homeassistant.components.light import ATTR_BRIGHTNESS, ATTR_EFFECT, ATTR_HS_COLOR
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.trimlight.const import (
    CONF_CONNECTION,
    CONF_DEVICE_CODE,
    CONF_HOST,
    CONF_NAME,
    CONNECTION_LOCAL,
    DOMAIN,
    HA_COLOR_EFFECT_NAME,
    LOCAL_SILENT_POLLS_TOLERATED,
)
from custom_components.trimlight.coordinator import TrimlightLocalCoordinator
from custom_components.trimlight.local import TrimlightLocalApi

from .fake_controller import (
    SUB_ADD,
    SUB_MODIFY,
    SUB_SHOW,
    SUB_SWITCH,
    FakeController,
    builtin_entry,
    custom_entry,
)
from .test_local import FAST

pytestmark = pytest.mark.usefixtures("enable_custom_integrations", "socket_enabled")

ENTITY_ID = "light.front_house"


@pytest.fixture
async def controller():
    fake = FakeController()
    await fake.start()
    yield fake
    await fake.stop()


@pytest.fixture
async def entry(hass, controller):
    """Set the integration up against the simulated controller."""

    def local_api(host, device_id, name):
        return TrimlightLocalApi(
            host, device_id, name, port=controller.port, timing=FAST
        )

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Front House",
        unique_id="TL12345678",
        data={
            CONF_CONNECTION: CONNECTION_LOCAL,
            CONF_HOST: "127.0.0.1",
            CONF_DEVICE_CODE: "TL12345678",
            CONF_NAME: "Front House",
        },
    )
    config_entry.add_to_hass(hass)
    with patch("custom_components.trimlight.TrimlightLocalApi", side_effect=local_api):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    yield config_entry
    # Unloading closes the connection a command leaves open for a moment.
    if config_entry.state is ConfigEntryState.LOADED:
        await hass.config_entries.async_unload(config_entry.entry_id)
        await hass.async_block_till_done()


async def _turn_on(hass, **data):
    await hass.services.async_call(
        "light", "turn_on", {"entity_id": ENTITY_ID, **data}, blocking=True
    )


async def _turn_off(hass):
    await hass.services.async_call(
        "light", "turn_off", {"entity_id": ENTITY_ID}, blocking=True
    )


async def test_local_entry_sets_up_a_light(hass, entry, controller):
    assert isinstance(entry.runtime_data, TrimlightLocalCoordinator)

    state = hass.states.get(ENTITY_ID)
    assert state.state == STATE_ON
    assert state.attributes[ATTR_EFFECT] == "NEW YEAR"
    assert state.attributes[ATTR_BRIGHTNESS] == 255
    assert state.attributes["effect_list"] == ["NEW YEAR", "INDEPENDENCE DAY", "RAINBOW"]

    # Prefixed, so the cloud's entity for the same controller can coexist.
    registry_entry = er.async_get(hass).async_get(ENTITY_ID)
    assert registry_entry.unique_id == "local_TL12345678"
    device = dr.async_get(hass).async_get(registry_entry.device_id)
    assert device.name == "Front House"
    assert device.manufacturer == "Trimlight"
    assert device.sw_version == "1.11.4162"


async def test_light_that_is_off_on_the_controller(hass, controller):
    controller.switch_state = 0
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Front House",
        unique_id="TL1",
        data={CONF_CONNECTION: CONNECTION_LOCAL, CONF_HOST: "127.0.0.1"},
    )
    config_entry.add_to_hass(hass)
    with patch(
        "custom_components.trimlight.TrimlightLocalApi",
        side_effect=lambda host, device_id, name: TrimlightLocalApi(
            host, device_id, name, port=controller.port, timing=FAST
        ),
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    # An entry made without a stored name goes by its title.
    assert hass.states.get(ENTITY_ID).state == STATE_OFF
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_entry_is_retried_while_the_controller_is_unreachable(hass, controller):
    await controller.stop()
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="TL1",
        data={CONF_CONNECTION: CONNECTION_LOCAL, CONF_HOST: "127.0.0.1"},
    )
    config_entry.add_to_hass(hass)
    with patch(
        "custom_components.trimlight.TrimlightLocalApi",
        side_effect=lambda host, device_id, name: TrimlightLocalApi(
            host, device_id, name, port=controller.port, timing=FAST
        ),
    ):
        assert not await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_turn_off(hass, entry, controller):
    await _turn_off(hass)
    assert controller.switch_state == 0
    assert hass.states.get(ENTITY_ID).state == STATE_OFF


async def test_turn_on_from_off_shows_the_last_effect_again(hass, entry, controller):
    await _turn_off(hass)
    controller.received.clear()

    await _turn_on(hass)

    assert controller.switch_state == 1
    # Powered on, then told what to show rather than trusted to resume.
    assert controller.sent(SUB_SWITCH) == [b"\x01"]
    assert controller.sent(SUB_SHOW) == [b"\x01"]
    assert hass.states.get(ENTITY_ID).attributes[ATTR_EFFECT] == "NEW YEAR"


async def test_pick_an_effect(hass, entry, controller):
    await _turn_on(hass, effect="RAINBOW")

    assert controller.current == builtin_entry(3, "RAINBOW", mode=7)[26:]
    state = hass.states.get(ENTITY_ID)
    assert state.attributes[ATTR_EFFECT] == "RAINBOW"
    # Nothing was written to the saved effects just to show one.
    assert controller.sent(SUB_MODIFY) == []
    assert controller.sent(SUB_ADD) == []


async def test_pick_a_colour_creates_and_then_reuses_one_slot(hass, entry, controller):
    await _turn_on(hass, hs_color=(120.0, 100.0))  # pure green

    slot = custom_entry(4, HA_COLOR_EFFECT_NAME, (1, 0, 255, 0))
    assert controller.entry(4) == slot
    assert controller.current == slot[26:]
    state = hass.states.get(ENTITY_ID)
    assert state.attributes[ATTR_EFFECT] == HA_COLOR_EFFECT_NAME
    assert state.attributes[ATTR_HS_COLOR] == (120.0, 100.0)

    await _turn_on(hass, hs_color=(240.0, 100.0), brightness=128)  # blue, dimmer

    slot = custom_entry(4, HA_COLOR_EFFECT_NAME, (1, 0, 0, 255), brightness=128)
    assert controller.entry(4) == slot
    assert controller.current == slot[26:]
    assert len(controller.library) == 4
    assert len(controller.sent(SUB_ADD)) == 1


async def test_colour_slot_made_earlier_is_found_by_name(hass, entry, controller):
    """After a restart the slot is looked up rather than made a second time."""
    controller.library.append(custom_entry(7, HA_COLOR_EFFECT_NAME, (1, 255, 0, 0)))
    await entry.runtime_data.async_refresh()

    await _turn_on(hass, hs_color=(120.0, 100.0))

    assert controller.sent(SUB_ADD) == []
    assert controller.entry(7) == custom_entry(7, HA_COLOR_EFFECT_NAME, (1, 0, 255, 0))
    assert len(controller.library) == 4


async def test_brightness_is_saved_into_the_running_effect(hass, entry, controller):
    await _turn_on(hass, brightness=77)

    assert controller.entry(1) == custom_entry(
        1, "NEW YEAR", (1, 0xDD, 0x64, 0x14), brightness=77
    )
    # And shown again, which is what makes the strip take the new brightness.
    assert controller.sent(SUB_SHOW) == [b"\x01"]
    assert controller.current[3] == 77
    assert hass.states.get(ENTITY_ID).attributes[ATTR_BRIGHTNESS] == 77


async def test_effect_with_brightness(hass, entry, controller):
    await _turn_on(hass, effect="RAINBOW", brightness=40)
    assert controller.entry(3) == builtin_entry(3, "RAINBOW", mode=7, brightness=40)
    assert controller.current == builtin_entry(3, "RAINBOW", mode=7, brightness=40)[26:]


async def test_changes_made_elsewhere_show_up_on_the_next_poll(hass, entry, controller):
    controller.show(2)
    controller.switch_state = 0

    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    state = hass.states.get(ENTITY_ID)
    assert state.state == STATE_OFF

    controller.switch_state = 1
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    state = hass.states.get(ENTITY_ID)
    assert state.state == STATE_ON
    assert state.attributes[ATTR_EFFECT] == "INDEPENDENCE DAY"


async def test_command_lost_on_the_way_is_sent_again(hass, entry, controller):
    controller.drop_subs = [SUB_SWITCH, SUB_SHOW]
    await _turn_on(hass, effect="RAINBOW")
    assert controller.current == builtin_entry(3, "RAINBOW", mode=7)[26:]
    assert len(controller.sent(SUB_SHOW)) == 2


async def test_command_fails_while_the_controller_serves_another_app(
    hass, entry, controller
):
    controller.silent = True
    with pytest.raises(HomeAssistantError, match="one app at a time"):
        await _turn_off(hass)
    # Rolled back: the light was not switched off.
    assert hass.states.get(ENTITY_ID).state == STATE_ON


async def test_light_keeps_its_state_while_the_trimlight_app_is_open(
    hass, entry, controller
):
    """Then drops out only if the controller stays silent for minutes."""
    controller.silent = True
    for _ in range(LOCAL_SILENT_POLLS_TOLERATED):
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        state = hass.states.get(ENTITY_ID)
        assert state.state == STATE_ON
        assert state.attributes[ATTR_EFFECT] == "NEW YEAR"

    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE

    controller.silent = False
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == STATE_ON


async def test_light_is_unavailable_when_the_controller_is_gone(hass, entry, controller):
    await controller.stop()
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE


async def test_unload_gives_the_controller_back(hass, entry, controller):
    await _turn_off(hass)
    assert controller.open_connections == 1  # kept for a command that may follow

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    for _ in range(50):
        if controller.open_connections == 0:
            break
        await hass.async_block_till_done()
    assert controller.open_connections == 0
