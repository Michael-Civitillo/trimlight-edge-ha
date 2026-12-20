"""DataUpdateCoordinator for Trimlight Edge."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    TrimlightApi,
    TrimlightApiError,
    TrimlightAuthError,
    mask_id,
    redact_device_ids,
)
from .const import (
    API_UNPARSEABLE_DEVICE_DATA_CODE,
    DOMAIN,
    HA_COLOR_EFFECT_NAME,
    UPDATE_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

# Translation key of the repair issue raised while the cloud can't parse a
# device's stored data. The per-device issue id is this key plus the device id.
UNPARSEABLE_DEVICE_DATA_ISSUE = "unparseable_device_data"


# Seconds between asking a controller to report and reading what the cloud
# holds for it. The report takes a moment to arrive. Read 0.4 s after the
# request, which is later than every poll used to read it, the cloud still
# answered with the report before: a controller that had been on for 30 s was
# shown as off, and Home Assistant saw every change one poll late. Read a
# second after the request it was current every time (measured with
# scripts/trimlight_lab.py).
SHADOW_SETTLE = 1.5


def unparseable_device_data_issue_id(device_id: str) -> str:
    """Return the repair issue id for a device whose stored data can't be parsed."""
    return f"{UNPARSEABLE_DEVICE_DATA_ISSUE}_{device_id}"


async def _pause(seconds: float) -> None:
    """Wait. A function of its own so that tests can stand in for the clock."""
    await asyncio.sleep(seconds)


class TrimlightCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls all devices for a single Trimlight account.

    coordinator.data is a dict keyed by deviceId, each value being a merged
    dict of the list-level fields (name, switchState, connectivity, state,
    fwVersionName) and the detail-level fields (effects, currentEffect, etc.).
    """

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, api: TrimlightApi
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=UPDATE_INTERVAL),
        )
        self.api = api
        # Device IDs whose detail fetch is currently failing, so the warning is
        # logged once per outage rather than on every poll.
        self._detail_failures: set[str] = set()
        # Device IDs with an "unparseable device data" repair issue raised, so
        # it can be cleared again on recovery, device removal, or unload.
        self._unparseable_issues: set[str] = set()
        # time.monotonic() of the last request for a report sent to each
        # device. A controller that is off loses commands for a few seconds
        # after one, so a turn-on needs to know how long ago it was.
        self._asked_at: dict[str, float] = {}
        # Whether a poll is under way, and the devices it has asked to report
        # so far. Until a device is in there, its request is still to come.
        self._poll_under_way = False
        self._asked_this_poll: set[str] = set()
        # time.monotonic() until which the poll stays away, per device that a
        # command sequence is under way for which a request for a report
        # would disturb.
        self._left_alone_until: dict[str, float] = {}
        # One poll at a time. The polls Home Assistant schedules never
        # overlap, but a light also asks for one of its own to see a delete
        # carried out (``async_refresh``), and that can fall in the middle of
        # a scheduled one. Two at once would ask each controller to report
        # twice over, and lose track of which have been asked.
        self._poll_lock = asyncio.Lock()
        # One light's commands at a time, of all the account's lights. A
        # command sequence keeps the poll away from every controller while
        # it runs (see ``leave_alone``), so the reports another light's
        # sequence checks its commands by would not come while it does.
        # Home Assistant only has the actions on an account's lights wait
        # for each other (PARALLEL_UPDATES) from 2026.5 on, and never a
        # turn-on's second try, which runs on its own.
        self.command_lock = asyncio.Lock()

    def seconds_since_asked(self, device_id: str) -> float | None:
        """Return how long ago a device was last asked to report, if ever.

        Zero while a poll is under way that has yet to ask it. The request is
        then about to go out, and a command sent to the device now would have
        it straight behind it, or in between itself and the next command.
        """
        if self.is_about_to_ask(device_id):
            return 0.0
        asked_at = self._asked_at.get(device_id)
        return None if asked_at is None else time.monotonic() - asked_at

    def is_about_to_ask(self, device_id: str) -> bool:
        """Return True while a poll is under way that has yet to ask a device.

        Its request to report is then still to come, and would land straight
        behind a command sent to the device now.
        """
        return self._poll_under_way and device_id not in self._asked_this_poll

    def leave_alone(self, device_id: str, seconds: float) -> None:
        """Keep the poll away for the next ``seconds``, for a device's sake.

        A poll that falls in that time sends nothing at all, and every device
        keeps the data from the poll before. Nothing at all rather than
        nothing to this one device, because the command sequences that were
        measured to work had the cloud to themselves, and a poll skipped here
        and there costs little.

        A later call for the same device replaces the one before it, so a
        sequence can ask for longer than it expects to need and shorten that
        once it is done. Always a bounded time: a sequence that dies must not
        stop the polling.
        """
        self._left_alone_until[device_id] = time.monotonic() + seconds

    def _poll_is_held_off(self) -> bool:
        """Return True while a command sequence wants the poll kept away."""
        now = time.monotonic()
        self._left_alone_until = {
            device_id: until
            for device_id, until in self._left_alone_until.items()
            if now < until
        }
        return bool(self._left_alone_until)

    async def async_shutdown(self) -> None:
        """Clear this entry's repair issues on unload.

        A reload raises them again on its first refresh if the data is still
        unparseable; removing the integration must not leave them dangling.
        """
        for device_id in list(self._unparseable_issues):
            self._clear_unparseable_issue(device_id)
        await super().async_shutdown()

    def _carry_forward(self, device: dict[str, Any], previous: dict[str, Any]) -> dict:
        """Merge fresh list-level fields over last-known detail, flagged stale.

        Keeps the effects list and timer schedule so the entity doesn't blank
        out while detail is unavailable; the list-level fields (notably
        connectivity) still refresh. The key is underscore-prefixed so it
        can't collide with a real API field or leak as a device attribute.
        """
        return {
            **previous.get(device["deviceId"], {}),
            **device,
            "_detail_stale": True,
        }

    def _handle_detail_failure(
        self, device: dict[str, Any], err: TrimlightApiError
    ) -> None:
        """Record a failed detail fetch: warn once per outage, repair when actionable.

        Error 12006 ("Device data could not be parsed") means the cloud can't
        make sense of what the controller has stored; users have traced it to
        duplicate or oddly named saved effects. Nothing here can fix that, but
        the user can from the Trimlight app, so it's surfaced as a repair
        issue instead of being left as a log line behind an empty effect list.
        """
        device_id: str = device["deviceId"]
        unparseable = err.code == API_UNPARSEABLE_DEVICE_DATA_CODE

        if device_id in self._detail_failures:
            _LOGGER.debug(
                "Still cannot fetch detail for device %s: %s",
                mask_id(device_id),
                err,
            )
        else:
            self._detail_failures.add(device_id)
            hint = ""
            if unparseable:
                hint = (
                    " (Trimlight's cloud cannot parse this controller's stored"
                    " data; see Settings > Repairs for what to check in the"
                    " Trimlight app)"
                )
            _LOGGER.warning(
                "Could not fetch detail for device %s: %s%s",
                mask_id(device_id),
                err,
                hint,
            )

        if unparseable and device_id not in self._unparseable_issues:
            self._unparseable_issues.add(device_id)
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                unparseable_device_data_issue_id(device_id),
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=UNPARSEABLE_DEVICE_DATA_ISSUE,
                translation_placeholders={
                    "device_name": device.get("name") or mask_id(device_id),
                    "color_effect": HA_COLOR_EFFECT_NAME,
                },
            )

    def _handle_detail_recovered(self, device_id: str) -> None:
        """Clear a device's outage bookkeeping once its detail fetch works again."""
        if device_id in self._detail_failures:
            self._detail_failures.discard(device_id)
            _LOGGER.info(
                "Device %s detail fetch recovered", mask_id(device_id)
            )
        self._clear_unparseable_issue(device_id)

    def _clear_unparseable_issue(self, device_id: str) -> None:
        """Delete the device's repair issue, if one was raised."""
        if device_id in self._unparseable_issues:
            self._unparseable_issues.discard(device_id)
            ir.async_delete_issue(
                self.hass, DOMAIN, unparseable_device_data_issue_id(device_id)
            )

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from the Trimlight API."""
        async with self._poll_lock:
            if self.data and self._poll_is_held_off():
                # A command sequence is under way that a request for a report
                # would disturb. The data stays as the last poll left it, the
                # stamps on it included, so nothing takes it for news.
                _LOGGER.debug(
                    "In the middle of a command sequence; skipping this poll"
                )
                return self.data

            # From here until each device has been asked, a command sequence
            # that must not have a request for a report near it holds back.
            self._poll_under_way = True
            try:
                return await self._poll()
            finally:
                self._poll_under_way = False
                self._asked_this_poll.clear()

    async def _poll(self) -> dict[str, Any]:
        """Ask every device to report and fetch what the cloud then holds."""
        try:
            devices = await self.api.get_devices()
        except TrimlightAuthError as err:
            raise ConfigEntryAuthFailed(
                f"Trimlight rejected the API credentials: {err}"
            ) from err
        except TrimlightApiError as err:
            raise UpdateFailed(
                f"Failed to list Trimlight devices: {err}"
            ) from err

        previous = self.data or {}
        result: dict[str, Any] = {}
        for device in devices:
            if not isinstance(device, dict) or "deviceId" not in device:
                # One malformed list entry must not fail the whole update.
                _LOGGER.warning("Skipping malformed device entry: %s", device)
                continue
            device_id: str = device["deviceId"]
            _LOGGER.debug("Device list-level data: %s", redact_device_ids(device))

            # An offline device can't push fresh shadow data, so skip the two
            # detail requests and keep the last-known detail. The entity is
            # unavailable while connectivity is 0 anyway.
            if device.get("connectivity") != 1:
                result[device_id] = self._carry_forward(device, previous)
                _LOGGER.debug(
                    "Device %s is offline; skipping detail fetch",
                    mask_id(device_id),
                )
                continue

            # Notify the device to push fresh shadow data, give the report
            # time to arrive, then fetch detail.
            asked_from = time.monotonic()
            asked = await self.api.notify_update_shadow(device_id)
            self._asked_at[device_id] = time.monotonic()
            self._asked_this_poll.add(device_id)
            await _pause(SHADOW_SETTLE)
            try:
                detail = await self.api.get_device(device_id)
                if not isinstance(detail, dict):
                    raise TrimlightApiError(
                        f"Unexpected device detail payload: {detail!r}"
                    )
            except TrimlightAuthError as err:
                raise ConfigEntryAuthFailed(
                    f"Trimlight rejected the API credentials: {err}"
                ) from err
            except TrimlightApiError as err:
                result[device_id] = self._carry_forward(device, previous)
                self._handle_detail_failure(device, err)
                continue

            self._handle_detail_recovered(device_id)

            merged = {**device, **detail}
            # When this device's detail was fetched, as time.monotonic(). The
            # update reaches the entities only once every device has been
            # fetched, which can be many seconds later when another device's
            # fetch keeps timing out, and the light entity needs to know how
            # old the effects list really is.
            merged["_fetched_at"] = time.monotonic()
            # The earliest the controller can have been asked for the report
            # this detail should hold: the report says nothing about anything
            # that happened after it. Left out when the cloud did not take
            # the request, since the detail may then only repeat an older
            # report.
            if asked is True:
                merged["_asked_at"] = asked_from
            # An explicit list is authoritative, even an empty one: the user
            # may genuinely have deleted every saved effect.
            effects = merged.get("effects")
            if isinstance(effects, list):
                merged["effects"] = [e for e in effects if isinstance(e, dict)]
            else:
                # The payload said nothing about effects. A controller does not
                # lose its saved effects spontaneously, and this has been seen
                # to happen on an otherwise successful fetch, so carry the last
                # known list forward rather than blanking the effect list in
                # the UI. With nothing to carry, leave the key absent: that is
                # what stops a color pick creating a duplicate slot blind.
                carried = previous.get(device_id, {}).get("effects")
                if isinstance(carried, list) and carried:
                    merged["effects"] = carried
                    merged["_effects_carried"] = True
                    _LOGGER.debug(
                        "Device %s reported no effects list; keeping the last"
                        " known %d effect(s)",
                        mask_id(device_id),
                        len(carried),
                    )
                else:
                    # Drop the key entirely rather than leaving a null behind.
                    # Its absence is the signal that no effect list has ever
                    # loaded, which is what blocks a blind color-slot create.
                    merged.pop("effects", None)
            _LOGGER.debug(
                "Device %s merged data keys: %s",
                mask_id(device_id),
                list(merged),
            )
            _LOGGER.debug(
                "Device %s switchState=%s currentEffect=%s daily=%s calendar=%s",
                mask_id(device_id),
                merged.get("switchState"),
                merged.get("currentEffect"),
                merged.get("daily"),
                merged.get("calendar"),
            )
            result[device_id] = merged

        # A device that dropped out of the account can't recover, so don't
        # leave its outage bookkeeping (or repair issue) dangling.
        listed = set(result)
        for device_id in self._unparseable_issues - listed:
            self._clear_unparseable_issue(device_id)
        self._detail_failures &= listed
        for device_id in set(self._asked_at) - listed:
            del self._asked_at[device_id]

        return result
