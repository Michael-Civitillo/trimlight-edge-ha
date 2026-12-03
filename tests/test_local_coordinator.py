"""Tests for the coordinator that polls a controller over the local network."""

import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.trimlight.api import TrimlightApiError
from custom_components.trimlight.const import DOMAIN, LOCAL_SILENT_POLLS_TOLERATED
from custom_components.trimlight.coordinator import TrimlightLocalCoordinator
from custom_components.trimlight.local import (
    TrimlightLocalApi,
    TrimlightLocalConnectError,
    TrimlightLocalNoAnswerError,
)

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

DEVICE_ID = "local_TL1"
BUSY = TrimlightLocalNoAnswerError("accepted the connection but did not answer")


def _detail():
    return {
        "deviceId": DEVICE_ID,
        "name": "Front House",
        "connectivity": 1,
        "switchState": 1,
        "effects": [{"id": 1, "name": "NEW YEAR"}],
    }


@pytest.fixture
def api():
    api = MagicMock(spec=TrimlightLocalApi)
    api.device_id = DEVICE_ID
    api.get_device = AsyncMock(side_effect=lambda *_: _detail())
    api.async_close = AsyncMock(return_value=None)
    return api


@pytest.fixture
def coordinator(hass, api):
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    return TrimlightLocalCoordinator(hass, entry, api)


async def test_data_is_keyed_by_device_id_like_the_cloud_coordinators(coordinator):
    before = time.monotonic()
    data = await coordinator._async_update_data()
    assert list(data) == [DEVICE_ID]
    assert data[DEVICE_ID]["effects"] == [{"id": 1, "name": "NEW YEAR"}]
    assert "_detail_stale" not in data[DEVICE_ID]
    # Stamped so the light entity can tell how old the effects list is.
    assert before <= data[DEVICE_ID]["_fetched_at"] <= time.monotonic()


async def test_unreachable_controller_fails_the_update(coordinator, api):
    api.get_device = AsyncMock(
        side_effect=TrimlightLocalConnectError("Cannot connect")
    )
    with pytest.raises(UpdateFailed, match="Cannot connect"):
        await coordinator._async_update_data()


async def test_unreadable_reply_fails_the_update(coordinator, api):
    api.get_device = AsyncMock(side_effect=TrimlightApiError("Unexpected data"))
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


async def test_silent_controller_on_the_first_poll_fails_the_update(coordinator, api):
    """With nothing known yet there is no state to keep."""
    api.get_device = AsyncMock(side_effect=BUSY)
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


async def test_silent_controller_keeps_its_last_known_state_for_a_while(
    coordinator, api
):
    """Opening the Trimlight app must not make the light drop out at once."""
    await coordinator.async_refresh()
    known_effects = coordinator.data[DEVICE_ID]["effects"]
    api.get_device = AsyncMock(side_effect=BUSY)

    for _ in range(LOCAL_SILENT_POLLS_TOLERATED):
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        kept = coordinator.data[DEVICE_ID]
        assert kept["_detail_stale"] is True
        assert kept["connectivity"] == 1
        # The very same list, so the entity does not take it for a new one.
        assert kept["effects"] is known_effects

    await coordinator.async_refresh()
    assert not coordinator.last_update_success


async def test_answering_again_clears_the_stale_flag_and_the_count(coordinator, api):
    await coordinator.async_refresh()
    api.get_device = AsyncMock(side_effect=BUSY)
    for _ in range(LOCAL_SILENT_POLLS_TOLERATED):
        await coordinator.async_refresh()

    api.get_device = AsyncMock(side_effect=lambda *_: _detail())
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert "_detail_stale" not in coordinator.data[DEVICE_ID]

    # A fresh run of silence is tolerated in full again.
    api.get_device = AsyncMock(side_effect=BUSY)
    for _ in range(LOCAL_SILENT_POLLS_TOLERATED):
        await coordinator.async_refresh()
        assert coordinator.last_update_success


async def test_recovers_after_being_shown_unavailable(coordinator, api):
    await coordinator.async_refresh()
    api.get_device = AsyncMock(side_effect=BUSY)
    for _ in range(LOCAL_SILENT_POLLS_TOLERATED + 2):
        await coordinator.async_refresh()
    assert not coordinator.last_update_success

    api.get_device = AsyncMock(side_effect=lambda *_: _detail())
    await coordinator.async_refresh()
    assert coordinator.last_update_success


async def test_shutdown_closes_the_connection(coordinator, api):
    await coordinator.async_shutdown()
    api.async_close.assert_awaited_once()
