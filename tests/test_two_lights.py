"""Two lights of one account given actions at the same time.

Each light keeps the poll away from every controller of the account while
one of its command sequences runs, and some sequences check what they sent
by the reports that poll brings. Home Assistant only has the actions on an
account's lights wait for each other (PARALLEL_UPDATES) from 2026.5 on, so
on older versions the coordinator's ``command_lock`` is what keeps one
light's sequence from running into the middle of another's.

The whole integration (API client, poll, lights) runs on the virtual clock
of test_measured_controller, against a cloud with two controllers that act
on every command at once and report it at once. Any failure here comes from
Home Assistant's side alone.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.trimlight_edge.const import (
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    DOMAIN,
    UPDATE_INTERVAL,
)

from .conftest import MOCK_DEVICE_DETAIL
from .test_measured_controller import _Answer, _AsyncioOnTheClock, _Clock

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

DEVICES = ("dev_a", "dev_b")
LIGHT_A, LIGHT_B = "light.light_a", "light.light_b"


class _TwoControllers:
    """A cloud with two controllers that do what they are sent, and report it at once."""

    def __init__(self, clock: _Clock) -> None:
        self.clock = clock
        self.busy = False
        # (device, command) in the order the cloud got them; requests to
        # report are left out.
        self.commands: list[tuple[str, str]] = []
        self.state: dict[str, dict[str, Any]] = {
            device: {
                "switchState": 1 if device == "dev_a" else 0,
                "overlayEffects": [],
                "deleted": set(),
            }
            for device in DEVICES
        }
        self.restored: list[str] = []

    async def request(self, method, url, headers=None, json=None) -> _Answer:
        # The real cloud answers error 20000 to requests that overlap.
        assert not self.busy, "two requests at once"
        self.busy = True
        try:
            await self.clock.sleep(0.31)
        finally:
            self.busy = False
        return _Answer(self._handle(url.split("/resources/")[1], json or {}))

    def _handle(self, path: str, body: dict[str, Any]) -> Any:
        if path == "devices":
            return {
                "total": 2,
                "current": 0,
                "data": [
                    {
                        "deviceId": device,
                        "name": f"Light {device[-1].upper()}",
                        "connectivity": 1,
                        "state": 0,
                        "fwVersionName": "1.17.75",
                    }
                    for device in DEVICES
                ],
            }
        device = body["deviceId"]
        state = self.state[device]
        payload = body.get("payload") or {}
        if path == "device/notify-update-shadow":
            return None
        if path == "device/get":
            return {
                **MOCK_DEVICE_DETAIL,
                "name": f"Light {device[-1].upper()}",
                "switchState": state["switchState"],
                "overlayEffects": state["overlayEffects"],
                "effects": [
                    effect
                    for effect in MOCK_DEVICE_DETAIL["effects"]
                    if effect["id"] not in state["deleted"]
                ],
            }
        if path == "device/data/backup/get":
            return {"backupKey": "key-1", "backupTime": "2026-12-01 09:00:00 EST"}
        if path == "device/update":
            state["switchState"] = payload["switchState"]
            self.commands.append((device, f"switch {payload['switchState']}"))
            return None
        if path == "device/effect/view":
            self.commands.append((device, f"view {payload['id']}"))
            return None
        if path == "device/effect/save":
            self.commands.append((device, f"save {payload['id']}"))
            return {"id": 99 if payload["id"] == -1 else payload["id"]}
        if path == "device/effect/overlay":
            state["overlayEffects"] = payload["overlayEffects"]
            self.commands.append((device, "overlays"))
            return None
        if path == "device/effect/delete":
            state["deleted"].add(payload["id"])
            self.commands.append((device, f"delete {payload['id']}"))
            return None
        if path == "device/data/backup/restore":
            self.restored.append(device)
            self.commands.append((device, "restore"))
            return None
        raise AssertionError(f"unexpected request to {path}")


@contextlib.asynccontextmanager
async def _two_lights(hass):
    """Set up one account with two controllers, polled on the virtual clock."""
    clock = _Clock()
    cloud = _TwoControllers(clock)
    loop = asyncio.get_running_loop()
    loop_debug = loop.get_debug()
    loop.set_debug(False)
    with (
        patch(
            "custom_components.trimlight_edge.async_get_clientsession",
            return_value=cloud,
        ),
        patch("custom_components.trimlight_edge.api.time", clock),
        patch(
            "custom_components.trimlight_edge.api.asyncio", _AsyncioOnTheClock(clock)
        ),
        patch("custom_components.trimlight_edge.coordinator.time", clock),
        patch("custom_components.trimlight_edge.light.time", clock),
        patch("custom_components.trimlight_edge.coordinator._pause", clock.sleep),
        patch("custom_components.trimlight_edge.light._pause", clock.sleep),
    ):
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="Trimlight (two controllers)",
            data={CONF_CLIENT_ID: "client", CONF_CLIENT_SECRET: "secret"},
            unique_id="client_two",
        )
        entry.add_to_hass(hass)
        assert await clock.until(hass.config_entries.async_setup(entry.entry_id))
        coordinator = entry.runtime_data
        coordinator.update_interval = None

        async def poll_for_ever() -> None:
            while True:
                await clock.sleep(UPDATE_INTERVAL)
                await coordinator.async_refresh()

        polling = asyncio.ensure_future(poll_for_ever())
        try:
            # Just after a poll, as most moments are.
            await clock.run(UPDATE_INTERVAL + 2)
            yield clock, cloud
        finally:
            polling.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await polling
            await clock.until(hass.config_entries.async_unload(entry.entry_id))
            loop.set_debug(loop_debug)


async def _call(hass, domain: str, service: str, entity_id: str, **fields) -> str:
    try:
        await hass.services.async_call(
            domain, service, {"entity_id": entity_id, **fields}, blocking=True
        )
    except Exception as err:  # the outcome is what is checked
        return f"{type(err).__name__}: {err}"
    return "ok"


def _one_after_the_other(commands: list[tuple[str, str]]) -> bool:
    """Return whether each controller's commands came in one unbroken run."""
    devices = [device for device, _ in commands]
    runs = [device for i, device in enumerate(devices) if i == 0 or devices[i - 1] != device]
    return len(runs) == len(set(runs))


_ACTIONS = {
    "set_overlays": {"name": "NEW YEAR", "snow": True},
    "restore_backup": {},
    "delete_pattern": {"name": "INDEPENDENCE DAY"},
}


@pytest.mark.parametrize("brightness", [120, None])
@pytest.mark.parametrize("action", list(_ACTIONS))
async def test_action_on_one_light_while_another_comes_on_from_off(
    hass, action, brightness
):
    """Both work, and each light's commands go out in one run.

    Light B coming on from off keeps the poll away for some twenty seconds,
    and light A's action checks what it sent by the reports that poll would
    bring. A turn-on with a brightness keeps it away longest.
    """
    async with _two_lights(hass) as (clock, cloud):
        assert hass.states.get(LIGHT_A).state == "on"
        assert hass.states.get(LIGHT_B).state == "off"
        fields = {} if brightness is None else {"brightness": brightness}

        results = await clock.until(
            asyncio.gather(
                _call(hass, "light", "turn_on", LIGHT_B, **fields),
                _call(hass, DOMAIN, action, LIGHT_A, **_ACTIONS[action]),
            )
        )

        assert results == ["ok", "ok"], cloud.commands
        assert _one_after_the_other(cloud.commands), cloud.commands
        light_a = hass.data["light"].get_entity(LIGHT_A)
        assert light_a._unverified_overlays is None
        assert light_a._unverified_restore is None
        assert light_a._unverified_delete is None
        if action == "set_overlays":
            assert cloud.state["dev_a"]["overlayEffects"] == [
                {"overlayType": 1, "targetEffect": 1}
            ]
        elif action == "delete_pattern":
            assert cloud.state["dev_a"]["deleted"] == {2}
        else:
            assert cloud.restored == ["dev_a"]
        assert hass.states.get(LIGHT_B).state == "on"


async def test_snow_and_lightning_on_both_lights_at_once(hass):
    """Each light gets its own, and neither call fails."""
    async with _two_lights(hass) as (clock, cloud):
        cloud.state["dev_b"]["switchState"] = 1
        await clock.run(UPDATE_INTERVAL)
        assert hass.states.get(LIGHT_B).state == "on"

        results = await clock.until(
            asyncio.gather(
                _call(hass, DOMAIN, "set_overlays", LIGHT_A, name="NEW YEAR", snow=True),
                _call(
                    hass, DOMAIN, "set_overlays", LIGHT_B, name="NEW YEAR", lightning=True
                ),
            )
        )

        assert results == ["ok", "ok"], cloud.commands
        assert _one_after_the_other(cloud.commands), cloud.commands
        assert cloud.state["dev_a"]["overlayEffects"] == [
            {"overlayType": 1, "targetEffect": 1}
        ]
        assert cloud.state["dev_b"]["overlayEffects"] == [
            {"overlayType": 0, "targetEffect": 1}
        ]
