"""Shared fixtures for Trimlight Edge tests."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.trimlight_edge.api import TrimlightApi
from custom_components.trimlight_edge.const import CONF_CLIENT_ID, CONF_CLIENT_SECRET

MOCK_DEVICE_ID = "device_abc123"
MOCK_DEVICE_NAME = "Front House"

# Shaped like the real /devices response. Note there is NO switchState here:
# a controller reports it only on the detail payload, so anything deriving
# on/off from the list alone has nothing to work with.
MOCK_DEVICE_LIST = [
    {
        "deviceId": MOCK_DEVICE_ID,
        "name": MOCK_DEVICE_NAME,
        "connectivity": 1,
        "state": 0,
        "fwVersionName": "1.17.4171",
    }
]

MOCK_DEVICE_DETAIL = {
    "name": MOCK_DEVICE_NAME,
    "switchState": 1,
    "connectivity": 1,
    "state": 0,
    "colorOrder": 0,
    "ic": 0,
    "fwVersionName": "1.17.4171",
    "ports": [
        {"id": 1, "start": 1, "end": 76},
        {"id": 2, "start": 77, "end": 92},
    ],
    # Custom effects (category 1; built-in effects are category 0).
    "effects": [
        {
            "id": 1,
            "name": "NEW YEAR",
            "category": 1,
            "mode": 0,
            "speed": 127,
            "brightness": 255,
            "pixels": [
                {"index": 0, "count": 1, "color": 14509076, "disable": False},
                *[
                    {"index": i, "count": 0, "color": 0, "disable": False}
                    for i in range(1, 30)
                ],
            ],
        },
        {
            "id": 2,
            "name": "INDEPENDENCE DAY",
            "category": 1,
            "mode": 0,
            "speed": 127,
            "brightness": 255,
            "pixels": [
                {"index": 0, "count": 5, "color": 16711680, "disable": False},
                {"index": 1, "count": 5, "color": 16777215, "disable": False},
                {"index": 2, "count": 5, "color": 255, "disable": False},
                *[
                    {"index": i, "count": 0, "color": 0, "disable": False}
                    for i in range(3, 30)
                ],
            ],
        },
    ],
    # Shaped like a real controller's currentEffect: it carries the running
    # pattern and no id, so the running effect has to be matched by content.
    "currentEffect": {
        "category": 1,
        "mode": 0,
        "speed": 127,
        "brightness": 255,
        "pixels": [
            {"index": 0, "count": 1, "color": 14509076, "disable": False},
            *[
                {"index": i, "count": 0, "color": 0, "disable": False}
                for i in range(1, 30)
            ],
        ],
    },
    "combinedEffect": {"effectIds": [], "interval": 5},
    "daily": [],
    "calendar": [],
    # Snow and lightning played over saved effects (API docs section 4.10).
    "overlayEffects": [],
}

MOCK_COORDINATOR_DATA = {
    MOCK_DEVICE_ID: {**MOCK_DEVICE_LIST[0], **MOCK_DEVICE_DETAIL}
}


@pytest.fixture
def mock_api():
    """Return a fully mocked TrimlightApi."""
    api = MagicMock(spec=TrimlightApi)
    api.get_devices = AsyncMock(return_value=MOCK_DEVICE_LIST)
    api.get_device = AsyncMock(return_value=MOCK_DEVICE_DETAIL)
    api.notify_update_shadow = AsyncMock(return_value=True)
    api.set_switch_state = AsyncMock(return_value=None)
    api.view_effect = AsyncMock(return_value=None)
    api.preview_effect = AsyncMock(return_value=None)
    api.save_effect = AsyncMock(return_value={"id": 99})
    api.delete_effect = AsyncMock(return_value=None)
    api.set_overlays = AsyncMock(return_value=None)
    api.create_backup = AsyncMock(return_value=None)
    api.get_backup = AsyncMock(return_value=None)
    api.restore_backup = AsyncMock(return_value=None)
    return api


@pytest.fixture
def mock_config_entry_data():
    """Return valid config entry data."""
    return {CONF_CLIENT_ID: "test_client_id", CONF_CLIENT_SECRET: "test_secret"}


@pytest.fixture(autouse=True)
def pauses():
    """Stand in for the integration's waits so no test really sleeps.

    The integration waits between commands (a controller coming on from off
    needs seconds before it takes another) and inside a poll. Each wait is
    recorded here instead, as ``("light" | "poll", seconds)`` in the order
    they were asked for, so a test can check them. A test that runs its own
    clock patches the two functions again.
    """
    waited: list[tuple[str, float]] = []

    async def light_pause(seconds: float) -> None:
        waited.append(("light", seconds))

    async def poll_pause(seconds: float) -> None:
        waited.append(("poll", seconds))

    with (
        patch("custom_components.trimlight_edge.light._pause", light_pause),
        patch("custom_components.trimlight_edge.coordinator._pause", poll_pause),
    ):
        yield waited
