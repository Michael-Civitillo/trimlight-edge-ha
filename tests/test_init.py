"""Tests for setting up a Trimlight config entry."""

from unittest.mock import MagicMock, patch

import pytest

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.trimlight_edge.const import (
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    DOMAIN,
)

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

CLIENT_ID = "0123456789abcdef9c1d"


async def _set_up(hass, title: str) -> MockConfigEntry:
    """Set up an entry with the given title against a cloud with no devices."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=title,
        data={CONF_CLIENT_ID: CLIENT_ID, CONF_CLIENT_SECRET: "secret"},
        unique_id=CLIENT_ID,
    )
    entry.add_to_hass(hass)
    with (
        patch("custom_components.trimlight_edge.TrimlightApi", return_value=MagicMock()),
        patch(
            "custom_components.trimlight_edge.async_get_clientsession",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.trimlight_edge.coordinator.TrimlightCoordinator"
            "._async_update_data",
            return_value={},
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


async def test_a_title_holding_the_whole_client_id_is_shortened(hass):
    """Entries made before titles were masked lose the Client ID at setup.

    Home Assistant prints the title in its own log lines, and those are
    pasted into bug reports. What identifies the account stays as it was.
    """
    entry = await _set_up(hass, f"Trimlight ({CLIENT_ID})")

    assert entry.title == "Trimlight (…9c1d)"
    assert entry.unique_id == CLIENT_ID
    assert entry.data[CONF_CLIENT_ID] == CLIENT_ID


async def test_a_title_the_user_chose_is_left_alone(hass):
    """Only the old default title is rewritten, never a renamed entry."""
    entry = await _set_up(hass, "Roof lights")

    assert entry.title == "Roof lights"


async def test_a_masked_title_is_not_touched_again(hass):
    """Setting up an entry that already has the new title changes nothing."""
    entry = await _set_up(hass, "Trimlight (…9c1d)")

    assert entry.title == "Trimlight (…9c1d)"
