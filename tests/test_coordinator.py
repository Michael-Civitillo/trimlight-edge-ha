"""Tests for the Trimlight coordinator."""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.trimlight_edge.api import (
    TrimlightApi,
    TrimlightApiError,
    TrimlightAuthError,
)
from custom_components.trimlight_edge.const import DOMAIN
from custom_components.trimlight_edge.coordinator import (
    SHADOW_SETTLE,
    TrimlightCoordinator,
    unparseable_device_data_issue_id,
)

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

DEVICE_ID = "dev1"
LIST_ENTRY = {
    "deviceId": DEVICE_ID,
    "name": "Front",
    "switchState": 1,
    "connectivity": 1,
}
DETAIL = {"effects": [{"id": 1, "name": "NEW YEAR"}], "daily": [], "calendar": []}


@pytest.fixture
def api():
    """Return a mocked TrimlightApi that succeeds by default."""
    api = MagicMock(spec=TrimlightApi)
    api.get_devices = AsyncMock(return_value=[dict(LIST_ENTRY)])
    api.notify_update_shadow = AsyncMock(return_value=True)
    api.get_device = AsyncMock(return_value=dict(DETAIL))
    return api


def _make_coordinator(hass, api):
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    return TrimlightCoordinator(hass, entry, api)


@pytest.fixture
def coordinator(hass, api):
    return _make_coordinator(hass, api)


async def test_list_failure_raises_update_failed(hass, api):
    """A failure listing devices must surface as UpdateFailed."""
    api.get_devices = AsyncMock(side_effect=TrimlightApiError("502 Bad Gateway"))
    coordinator = _make_coordinator(hass, api)
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


async def test_auth_failure_raises_config_entry_auth_failed(hass, api):
    """Rejected credentials must trigger HA's reauth flow, not a retry loop."""
    api.get_devices = AsyncMock(
        side_effect=TrimlightAuthError("API auth error 10001: auth error")
    )
    coordinator = _make_coordinator(hass, api)
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


async def test_detail_auth_failure_raises_config_entry_auth_failed(coordinator, api):
    """An auth rejection on the detail call is not a per-device outage."""
    api.get_device = AsyncMock(
        side_effect=TrimlightAuthError("API auth error 10001: auth error")
    )
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


async def test_merges_list_and_detail(coordinator):
    """A healthy poll merges list-level and detail-level fields."""
    data = await coordinator._async_update_data()
    assert data[DEVICE_ID]["name"] == "Front"
    assert data[DEVICE_ID]["effects"][0]["name"] == "NEW YEAR"


async def test_detail_is_stamped_with_when_it_was_fetched(coordinator, api):
    """Each device's detail carries the time it was fetched, not delivered.

    The update reaches the light only after every device has been fetched,
    which can be much later when another device's fetch keeps timing out, and
    the light judges how old an effects list is from this stamp.
    """
    # Patch the coordinator's own reference to the module, not the shared
    # time.monotonic the event loop runs on.
    with patch("custom_components.trimlight_edge.coordinator.time") as time_mock:
        # The clock moves on a hundred seconds with each device's detail.
        now = [0.0]

        async def get_device(device_id):
            now[0] += 100.0
            return dict(DETAIL)

        time_mock.monotonic.side_effect = lambda: now[0]
        api.get_device = AsyncMock(side_effect=get_device)
        api.get_devices = AsyncMock(
            return_value=[dict(LIST_ENTRY), {**LIST_ENTRY, "deviceId": "dev2"}]
        )
        data = await coordinator._async_update_data()
    assert data[DEVICE_ID]["_fetched_at"] == 100.0
    assert data["dev2"]["_fetched_at"] == 200.0


async def test_effects_list_is_normalised(coordinator, api):
    """Only an explicit list is taken as the device's saved effects.

    A missing or null list is not evidence the device has none, so the key is
    left absent when nothing is known yet. That absence is what stops a color
    pick creating an "HA Color" slot blind.
    """
    api.get_device = AsyncMock(return_value={"daily": [], "calendar": []})
    data = await coordinator._async_update_data()
    assert "effects" not in data[DEVICE_ID]

    api.get_device = AsyncMock(return_value={"effects": None})
    data = await coordinator._async_update_data()
    assert "effects" not in data[DEVICE_ID]

    # Entries that aren't objects are dropped rather than left to crash the
    # entity's effect list.
    api.get_device = AsyncMock(
        return_value={"effects": [None, {"id": 1, "name": "NEW YEAR"}, 7]}
    )
    data = await coordinator._async_update_data()
    assert data[DEVICE_ID]["effects"] == [{"id": 1, "name": "NEW YEAR"}]


async def test_a_missing_effects_list_keeps_the_last_known_one(coordinator, api):
    """A detail that says nothing about effects must not blank the effect list.

    Regression test: a controller with saved effects was seen answering an
    otherwise successful detail fetch without an effects list, which emptied
    the effect dropdown in Home Assistant until a later poll refilled it.
    Controllers do not lose their saved effects spontaneously, so the last
    known list is kept instead.
    """
    coordinator.data = await coordinator._async_update_data()
    assert coordinator.data[DEVICE_ID]["effects"] == [{"id": 1, "name": "NEW YEAR"}]

    api.get_device = AsyncMock(return_value={"daily": [], "calendar": []})
    data = await coordinator._async_update_data()
    assert data[DEVICE_ID]["effects"] == [{"id": 1, "name": "NEW YEAR"}]
    assert data[DEVICE_ID]["_effects_carried"] is True

    # An explicit empty list IS authoritative: the user may have deleted them.
    coordinator.data = data
    api.get_device = AsyncMock(return_value={"effects": []})
    data = await coordinator._async_update_data()
    assert data[DEVICE_ID]["effects"] == []
    assert "_effects_carried" not in data[DEVICE_ID]


async def test_malformed_list_entry_is_skipped(coordinator, api):
    """One list entry without a deviceId must not fail the whole update."""
    api.get_devices = AsyncMock(
        return_value=[{"name": "ghost"}, dict(LIST_ENTRY)]
    )
    data = await coordinator._async_update_data()
    assert list(data) == [DEVICE_ID]


async def test_detail_none_treated_as_failure(coordinator, api):
    """A success response without a payload must not crash the merge."""
    coordinator.data = await coordinator._async_update_data()

    api.get_device = AsyncMock(return_value=None)
    data = await coordinator._async_update_data()
    assert data[DEVICE_ID]["_detail_stale"] is True
    # Last-known detail survives, same as any other detail failure.
    assert data[DEVICE_ID]["effects"][0]["name"] == "NEW YEAR"


async def test_offline_device_skips_detail_fetch(coordinator, api):
    """An offline device keeps last-known detail without extra requests."""
    coordinator.data = await coordinator._async_update_data()

    api.get_devices = AsyncMock(return_value=[{**LIST_ENTRY, "connectivity": 0}])
    api.notify_update_shadow.reset_mock()
    api.get_device.reset_mock()

    data = await coordinator._async_update_data()
    api.notify_update_shadow.assert_not_called()
    api.get_device.assert_not_called()
    assert data[DEVICE_ID]["connectivity"] == 0
    assert data[DEVICE_ID]["_detail_stale"] is True
    assert data[DEVICE_ID]["effects"][0]["name"] == "NEW YEAR"


async def test_detail_failure_preserves_previous_detail(coordinator, api):
    """A failing detail fetch keeps its last-known detail; list fields refresh."""
    coordinator.data = await coordinator._async_update_data()

    api.get_device = AsyncMock(
        side_effect=TrimlightApiError("API error 10008: Device is offline")
    )

    data = await coordinator._async_update_data()
    # ...the effect list survives so the entity doesn't blank out.
    assert data[DEVICE_ID]["effects"][0]["name"] == "NEW YEAR"
    assert data[DEVICE_ID]["_detail_stale"] is True


async def test_detail_failure_without_prior_detail_keeps_list(coordinator, api):
    """If detail never succeeded, fall back to list-only data (no crash)."""
    api.get_device = AsyncMock(side_effect=TrimlightApiError("boom"))
    data = await coordinator._async_update_data()
    assert data[DEVICE_ID]["name"] == "Front"
    assert "effects" not in data[DEVICE_ID]


async def test_detail_failure_warns_once(coordinator, api, caplog):
    """Repeated detail failures must warn once, not on every poll."""
    api.get_device = AsyncMock(side_effect=TrimlightApiError("boom"))
    with caplog.at_level(
        logging.WARNING, logger="custom_components.trimlight_edge.coordinator"
    ):
        coordinator.data = await coordinator._async_update_data()
        await coordinator._async_update_data()
        await coordinator._async_update_data()

    warnings = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and "Could not fetch detail" in r.getMessage()
    ]
    assert len(warnings) == 1


async def test_logs_never_carry_a_full_device_id(coordinator, api, caplog):
    """People paste these lines into public issues, so ids are masked.

    Covers every coordinator line that names a controller: the list-level
    dump, a failure, a repeat failure, the recovery and the merged state.
    """
    long_id = "0123456789abcdef4e2a"
    entry = {**LIST_ENTRY, "deviceId": long_id}
    api.get_devices = AsyncMock(return_value=[dict(entry)])
    api.get_device = AsyncMock(side_effect=TrimlightApiError("boom"))
    with caplog.at_level(logging.DEBUG, logger="custom_components.trimlight_edge"):
        coordinator.data = await coordinator._async_update_data()
        coordinator.data = await coordinator._async_update_data()
        api.get_device = AsyncMock(return_value=dict(DETAIL))
        coordinator.data = await coordinator._async_update_data()

    messages = [r.getMessage() for r in caplog.records]
    assert any("Could not fetch detail for device …4e2a" in m for m in messages)
    assert any("…4e2a detail fetch recovered" in m for m in messages)
    assert not [m for m in messages if long_id in m]
    # The data itself still carries the real id.
    assert long_id in coordinator.data


async def test_detail_recovers_after_failure(coordinator, api):
    """Once detail fetch recovers, the failure flag clears for next time."""
    api.get_device = AsyncMock(side_effect=TrimlightApiError("boom"))
    coordinator.data = await coordinator._async_update_data()
    assert DEVICE_ID in coordinator._detail_failures

    api.get_device = AsyncMock(return_value=dict(DETAIL))
    await coordinator._async_update_data()
    assert DEVICE_ID not in coordinator._detail_failures


async def test_detail_failure_marks_data_stale(coordinator, api):
    """Carried-forward detail is flagged stale so consumers don't trust it."""
    coordinator.data = await coordinator._async_update_data()
    assert "_detail_stale" not in coordinator.data[DEVICE_ID]

    api.get_device = AsyncMock(side_effect=TrimlightApiError("boom"))
    data = await coordinator._async_update_data()
    assert data[DEVICE_ID]["_detail_stale"] is True

    # A successful poll clears the stale marker again.
    api.get_device = AsyncMock(return_value=dict(DETAIL))
    coordinator.data = data
    data = await coordinator._async_update_data()
    assert "_detail_stale" not in data[DEVICE_ID]


# --------------------------------------------------------------------------- #
# Unparseable device data (API error 12006) -> repair issue                    #
# --------------------------------------------------------------------------- #

_UNPARSEABLE = TrimlightApiError(
    "API error 12006: Device data could not be parsed. Please synchronize the"
    " device and retry. (invalid recovered effect boundary, declared 14 and"
    " candidate 13)",
    code=12006,
)


def _issue(hass):
    """Return the device's unparseable-data repair issue, if raised."""
    return ir.async_get(hass).async_get_issue(
        DOMAIN, unparseable_device_data_issue_id(DEVICE_ID)
    )


async def test_unparseable_detail_raises_repair_issue(hass, coordinator, api, caplog):
    """Error 12006 on the detail fetch raises an actionable repair issue.

    Regression test for #22: the cloud can't parse what the controller has
    stored and only the user can fix that from the Trimlight app, so it must
    show up in Settings > Repairs rather than only as a log line behind an
    empty effect list.
    """
    api.get_device = AsyncMock(side_effect=_UNPARSEABLE)
    with caplog.at_level(
        logging.WARNING, logger="custom_components.trimlight_edge.coordinator"
    ):
        data = await coordinator._async_update_data()

    # The device stays usable for on/off from its list-level data.
    assert data[DEVICE_ID]["name"] == "Front"
    assert data[DEVICE_ID]["_detail_stale"] is True

    issue = _issue(hass)
    assert issue is not None
    assert issue.severity == ir.IssueSeverity.WARNING
    assert issue.is_fixable is False
    assert issue.translation_key == "unparseable_device_data"
    assert issue.translation_placeholders == {
        "device_name": "Front",
        "color_effect": "HA Color",
    }
    # The log line points at the repair issue instead of leaving the user to
    # make sense of the raw API error.
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "12006" in warnings[0]
    assert "Settings > Repairs" in warnings[0]


async def test_unparseable_issue_clears_on_recovery(hass, coordinator, api):
    """The repair issue goes away once the device's data loads again."""
    api.get_device = AsyncMock(side_effect=_UNPARSEABLE)
    coordinator.data = await coordinator._async_update_data()
    assert _issue(hass) is not None

    api.get_device = AsyncMock(return_value=dict(DETAIL))
    data = await coordinator._async_update_data()
    assert _issue(hass) is None
    assert DEVICE_ID not in coordinator._detail_failures
    assert data[DEVICE_ID]["effects"][0]["name"] == "NEW YEAR"


async def test_unparseable_issue_raised_once_per_outage(hass, coordinator, api):
    """Repeated 12006 polls don't keep re-creating the same issue."""
    api.get_device = AsyncMock(side_effect=_UNPARSEABLE)
    coordinator.data = await coordinator._async_update_data()
    assert _issue(hass) is not None

    with patch(
        "custom_components.trimlight_edge.coordinator.ir.async_create_issue"
    ) as create_issue:
        await coordinator._async_update_data()
        await coordinator._async_update_data()
    create_issue.assert_not_called()
    assert _issue(hass) is not None


async def test_other_detail_failures_raise_no_repair_issue(hass, coordinator, api):
    """Only the unparseable-data error is something the user can act on."""
    api.get_device = AsyncMock(
        side_effect=TrimlightApiError("API error 10008: Device is offline", code=10008)
    )
    await coordinator._async_update_data()
    assert _issue(hass) is None

    api.get_device = AsyncMock(side_effect=TrimlightApiError("502 Bad Gateway"))
    await coordinator._async_update_data()
    assert _issue(hass) is None


async def test_unparseable_issue_clears_when_device_removed(hass, coordinator, api):
    """A device dropped from the account doesn't leave its issue dangling."""
    api.get_device = AsyncMock(side_effect=_UNPARSEABLE)
    coordinator.data = await coordinator._async_update_data()
    assert _issue(hass) is not None

    api.get_devices = AsyncMock(return_value=[])
    await coordinator._async_update_data()
    assert _issue(hass) is None
    assert DEVICE_ID not in coordinator._detail_failures


async def test_unparseable_issue_clears_on_shutdown(hass, coordinator, api):
    """Unloading the entry clears its repair issues (a reload re-raises them)."""
    api.get_device = AsyncMock(side_effect=_UNPARSEABLE)
    coordinator.data = await coordinator._async_update_data()
    assert _issue(hass) is not None

    await coordinator.async_shutdown()
    assert _issue(hass) is None


# --------------------------------------------------------------------------- #
# Asking a controller to report, and when not to                              #
# --------------------------------------------------------------------------- #


class _Clock:
    """Stands in for the ``time`` module where the coordinator reads the clock."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock():
    """Give the coordinator a clock the test moves by hand."""
    clock = _Clock()
    with patch("custom_components.trimlight_edge.coordinator.time", clock):
        yield clock


async def test_report_is_given_time_to_arrive(coordinator, api, pauses):
    """The detail is read a moment after the controller is asked to report.

    Read 0.4 s after the request, as every poll used to, the cloud still
    answered with the report before it: on a real controller a light that had
    been on for 30 s was still shown as off, and Home Assistant saw every
    change one poll late. Read a second after the request, it was current
    every time.
    """

    async def notify(device_id):
        pauses.append("notify")
        return True

    async def get_device(device_id):
        pauses.append("get")
        return dict(DETAIL)

    api.notify_update_shadow = AsyncMock(side_effect=notify)
    api.get_device = AsyncMock(side_effect=get_device)
    await coordinator._async_update_data()

    assert pauses == ["notify", ("poll", SHADOW_SETTLE), "get"]
    assert SHADOW_SETTLE >= 1.0


async def test_detail_says_when_its_report_was_asked_for(coordinator, api, clock):
    """A detail carries the earliest moment its report can have been asked for.

    The light uses it to tell whether a report can already show what a command
    did. The request takes a while to go out, and the report can describe the
    controller at any moment from when it was sent, so the stamp is from
    before the request.
    """

    async def notify(device_id):
        clock.now += 2.0  # The request spends two seconds on the way.
        return True

    api.notify_update_shadow = AsyncMock(side_effect=notify)
    data = await coordinator._async_update_data()
    assert data[DEVICE_ID]["_asked_at"] == 1000.0


async def test_detail_is_not_stamped_when_the_request_failed(coordinator, api, clock):
    """Without a request that went through, the detail proves nothing new.

    It may only repeat the report before it, so it is not marked as an answer
    to anything.
    """
    api.notify_update_shadow = AsyncMock(return_value=False)
    data = await coordinator._async_update_data()
    assert "_asked_at" not in data[DEVICE_ID]
    assert data[DEVICE_ID]["effects"][0]["name"] == "NEW YEAR"


async def test_knows_how_long_ago_a_controller_was_asked_to_report(
    coordinator, api, clock
):
    """A turn-on needs the time since the controller was last asked to report.

    A controller that is off loses the commands that follow such a request
    closely. Counted from when the request was done, the latest moment it can
    have reached the controller.
    """
    assert coordinator.seconds_since_asked(DEVICE_ID) is None

    async def notify(device_id):
        clock.now += 2.0  # The request spends two seconds on the way.
        return False  # Even a request that failed may have got through.

    api.notify_update_shadow = AsyncMock(side_effect=notify)
    await coordinator._async_update_data()

    assert coordinator.seconds_since_asked(DEVICE_ID) == 0.0
    clock.now += 5.0
    assert coordinator.seconds_since_asked(DEVICE_ID) == 5.0
    assert coordinator.seconds_since_asked("another device") is None


async def test_poll_that_has_begun_counts_as_a_request_about_to_be_made(
    coordinator, api, clock
):
    """From the moment a poll starts, its request to report is as good as sent.

    A poll first lists the devices, and only then asks each to report. A
    turn-on that began in between saw the last request a whole poll back,
    went ahead, and had this poll's request land between its two commands,
    which is the one thing that leaves the strip dark. So the time since the
    last request reads zero from the start of a poll until the request has
    been made, and the true time from then on, the rest of the poll included.
    """
    coordinator.data = await coordinator._async_update_data()
    clock.now += 30.0
    seen = {}

    async def get_devices():
        seen["listing devices"] = coordinator.seconds_since_asked(DEVICE_ID)
        return [dict(LIST_ENTRY)]

    async def notify(device_id):
        seen["asking"] = coordinator.seconds_since_asked(DEVICE_ID)
        clock.now += 0.5
        return True

    async def get_device(device_id):
        clock.now += 1.5
        seen["reading the detail"] = coordinator.seconds_since_asked(DEVICE_ID)
        return dict(DETAIL)

    api.get_devices = AsyncMock(side_effect=get_devices)
    api.notify_update_shadow = AsyncMock(side_effect=notify)
    api.get_device = AsyncMock(side_effect=get_device)
    await coordinator._async_update_data()

    assert seen == {
        "listing devices": 0.0,
        "asking": 0.0,
        "reading the detail": 1.5,
    }
    assert coordinator.seconds_since_asked(DEVICE_ID) == 1.5


async def test_poll_that_failed_is_no_longer_about_to_ask(coordinator, api, clock):
    """A poll that dies listing the devices does not hold turn-ons back for good."""
    coordinator.data = await coordinator._async_update_data()
    clock.now += 30.0
    api.get_devices = AsyncMock(side_effect=TrimlightApiError("502 Bad Gateway"))
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    assert coordinator.seconds_since_asked(DEVICE_ID) == 30.0


async def test_poll_sends_nothing_while_a_controller_is_left_alone(
    coordinator, api, clock
):
    """A poll that falls inside a command sequence is skipped whole.

    On a real controller a request for a report between the two commands of a
    turn-on left the strip dark. The sequences that were measured to work had
    the cloud to themselves, so nothing is sent at all, the device list
    included, and the data stays exactly as the poll before left it.
    """
    coordinator.data = await coordinator._async_update_data()
    api.reset_mock()

    coordinator.leave_alone(DEVICE_ID, 20.0)
    clock.now += 19.0
    assert await coordinator._async_update_data() is coordinator.data
    assert api.mock_calls == []

    clock.now += 2.0
    data = await coordinator._async_update_data()
    api.notify_update_shadow.assert_awaited_once_with(DEVICE_ID)
    assert data is not coordinator.data


async def test_leaving_alone_can_be_cut_short(coordinator, api, clock):
    """A sequence asks for longer than it needs, then says when it is done."""
    coordinator.data = await coordinator._async_update_data()
    api.reset_mock()

    coordinator.leave_alone(DEVICE_ID, 60.0)
    coordinator.leave_alone(DEVICE_ID, 3.5)
    clock.now += 4.0
    await coordinator._async_update_data()
    api.notify_update_shadow.assert_awaited_once_with(DEVICE_ID)


async def test_first_poll_is_never_skipped(coordinator, api, clock):
    """With no data yet there is nothing to keep, so the poll goes ahead."""
    coordinator.leave_alone(DEVICE_ID, 60.0)
    data = await coordinator._async_update_data()
    assert data[DEVICE_ID]["effects"][0]["name"] == "NEW YEAR"
