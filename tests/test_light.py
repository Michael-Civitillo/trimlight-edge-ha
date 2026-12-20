"""Tests for the Trimlight light entity."""

import asyncio
import re
from datetime import datetime
from unittest.mock import MagicMock, call, patch

import pytest
import voluptuous as vol
from homeassistant.components.light import ATTR_BRIGHTNESS, ATTR_EFFECT, ATTR_HS_COLOR
from homeassistant.const import (
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_platform
from homeassistant.util import dt as dt_util

from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    mock_restore_cache,
    mock_restore_cache_with_extra_data,
)

from custom_components.trimlight_edge.api import TrimlightApiError, TrimlightAuthError
from custom_components.trimlight_edge.const import (
    DOMAIN,
    EFFECT_CATEGORY_BUILTIN,
    EFFECT_CATEGORY_CUSTOM,
    HA_COLOR_EFFECT_NAME,
    PATTERN_MAX_SAVED,
    SERVICE_CREATE_BACKUP,
    SERVICE_DELETE_PATTERN,
    SERVICE_GET_BACKUP,
    SERVICE_GET_PATTERNS,
    SERVICE_RESTORE_BACKUP,
    SERVICE_SAVE_PATTERN,
    SERVICE_SET_OVERLAYS,
    SERVICE_SHOW_PATTERN,
    UPDATE_INTERVAL,
)
from custom_components.trimlight_edge.coordinator import SHADOW_SETTLE
from custom_components.trimlight_edge.light import (
    _BACKUP_LOOKS,
    _BACKUP_SETTLE,
    _COMMAND_COOLDOWN,
    _CONFIRM_AFTER,
    _DELETE_CLEARANCE,
    _DELETE_LOOKS,
    _QUIET_AFTER_TURN_ON,
    _QUIET_LIMIT,
    _REPORT_CLEARANCE,
    _RESTORE_SETTLE,
    _WAKE_SETTLE,
    _api_color_to_hs,
    _effect_category,
    _hs_to_api_color,
    _match_running_effect,
    _running_color,
    _now_in_window,
    _scheduled_effect_ids,
    _timer_schedule_is_on,
    _time_to_minutes,
)

from .conftest import (
    MOCK_COORDINATOR_DATA,
    MOCK_DEVICE_DETAIL,
    MOCK_DEVICE_ID,
    MOCK_DEVICE_LIST,
    MOCK_DEVICE_NAME,
)

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


def _timer_device(daily, *, switch_state=2):
    """Build coordinator data for a device in timer mode with a daily schedule."""
    return {
        MOCK_DEVICE_ID: {
            **MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID],
            "switchState": switch_state,
            "daily": daily,
        }
    }


def _daily_entry(start, end, *, enable=True, repetition=1):
    """Build one daily timer on-window from (hour, minute) tuples.

    repetition: 0=today only, 1=everyday, 2=week days, 3=weekend.
    """
    return {
        "enable": enable,
        "effectId": 1,
        "repetition": repetition,
        "startTime": {"hours": start[0], "minutes": start[1]},
        "endTime": {"hours": end[0], "minutes": end[1]},
    }


def _calendar_entry(start_date, end_date, start, end, *, enable=True):
    """Build one calendar event from (month, day) and (hour, minute) tuples."""
    return {
        "effectId": 1,
        "enable": enable,
        "startDate": {"month": start_date[0], "day": start_date[1]},
        "endDate": {"month": end_date[0], "day": end_date[1]},
        "startTime": {"hours": start[0], "minutes": start[1]},
        "endTime": {"hours": end[0], "minutes": end[1]},
    }


# June 2026: 22nd is a Monday (weekday), 27th is a Saturday (weekend).
_MONDAY = datetime(2026, 6, 22, 20, 0)
_SATURDAY = datetime(2026, 6, 27, 20, 0)


async def _setup_integration(hass, mock_api, *, coordinator_data=None, entry_id="test_entry", unique_id="test_client_id"):
    """Helper: set up the integration with a mocked API and return the coordinator."""
    data = coordinator_data if coordinator_data is not None else MOCK_COORDINATOR_DATA
    with (
        patch("custom_components.trimlight_edge.TrimlightApi", return_value=mock_api),
        patch(
            "custom_components.trimlight_edge.async_get_clientsession",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.trimlight_edge.coordinator.TrimlightCoordinator._async_update_data",
            return_value=data,
        ),
    ):
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="Trimlight (test)",
            data={"client_id": "test", "client_secret": "secret"},
            entry_id=entry_id,
            unique_id=unique_id,
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        return entry.runtime_data


def _entity_id() -> str:
    return f"light.{MOCK_DEVICE_NAME.lower().replace(' ', '_')}"


async def test_light_is_on(hass, mock_api):
    """Light should be ON when switchState is 1 (manual)."""
    await _setup_integration(hass, mock_api)
    state = hass.states.get(_entity_id())
    assert state is not None
    assert state.state == STATE_ON


async def test_light_is_off(hass, mock_api):
    """Light should be OFF when switchState is 0."""
    off_data = {
        MOCK_DEVICE_ID: {**MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID], "switchState": 0}
    }
    await _setup_integration(
        hass, mock_api,
        coordinator_data=off_data,
        entry_id="test_entry_off",
        unique_id="test_client_id_off",
    )
    state = hass.states.get(_entity_id())
    assert state is not None
    assert state.state == STATE_OFF


# --------------------------------------------------------------------------- #
# Timer-mode schedule evaluation                                              #
# --------------------------------------------------------------------------- #


def test_time_to_minutes_parses_variants():
    assert _time_to_minutes({"hours": 18, "minutes": 30}) == 18 * 60 + 30
    assert _time_to_minutes({"hour": 6, "minute": 5}) == 6 * 60 + 5
    assert _time_to_minutes({"hours": 0, "minutes": 0}) == 0
    assert _time_to_minutes(None) is None
    assert _time_to_minutes({"hours": 9}) is None
    # Out-of-range values are rejected instead of silently wrapped into a
    # valid-looking window.
    assert _time_to_minutes({"hours": 25, "minutes": 0}) is None
    assert _time_to_minutes({"hours": 10, "minutes": 75}) is None
    assert _time_to_minutes({"hours": -1, "minutes": 0}) is None
    assert _time_to_minutes({"hours": 24, "minutes": 1}) is None


def test_time_to_minutes_reads_midnight_at_the_end_of_the_day():
    """24:00 is midnight, not a broken value.

    Regression test: the API documents hours as [1, 24], so a timer ending at
    midnight reports 24:00. Rejecting it threw the whole window away, which
    left Home Assistant reporting the light on all day.
    """
    assert _time_to_minutes({"hours": 24, "minutes": 0}) == 0
    # A carried 23:60 is the same instant.
    assert _time_to_minutes({"hours": 23, "minutes": 60}) == 0
    # Minutes of 60 roll into the next hour the same way.
    assert _time_to_minutes({"hours": 10, "minutes": 60}) == 11 * 60
    # And the ordinary values still parse as before.
    assert _time_to_minutes({"hours": 0, "minutes": 0}) == 0
    assert _time_to_minutes({"hours": 23, "minutes": 59}) == 23 * 60 + 59


def test_timer_window_ending_at_midnight_is_honoured():
    """An evening schedule ending at 24:00 must drive on/off, not be dropped."""
    data = {"daily": [_daily_entry((18, 0), (24, 0))]}
    assert _timer_schedule_is_on(data, datetime(2026, 6, 24, 12, 0)) is False
    assert _timer_schedule_is_on(data, datetime(2026, 6, 24, 17, 59)) is False
    assert _timer_schedule_is_on(data, datetime(2026, 6, 24, 18, 0)) is True
    assert _timer_schedule_is_on(data, datetime(2026, 6, 24, 23, 59)) is True
    # Midnight is the end of the window, and the end is exclusive.
    assert _timer_schedule_is_on(data, datetime(2026, 6, 24, 0, 0)) is False


async def test_timer_mode_off_outside_a_window_ending_at_midnight(hass, mock_api):
    """The entity reports off outside an evening window that ends at 24:00.

    Before this, such a window was discarded, so timer mode fell back to
    reporting the light on around the clock.
    """
    data = _timer_device([_daily_entry((18, 0), (24, 0))])
    with patch(
        "custom_components.trimlight_edge.light.dt_util.now",
        return_value=datetime(2026, 6, 24, 12, 0),
    ):
        await _setup_integration(
            hass, mock_api, coordinator_data=data,
            entry_id="test_entry_midnight", unique_id="test_client_id_midnight",
        )
        assert hass.states.get(_entity_id()).state == STATE_OFF


def test_now_in_window_same_day():
    # 18:00 -> 23:00
    assert _now_in_window(20 * 60, 18 * 60, 23 * 60) is True
    assert _now_in_window(17 * 60, 18 * 60, 23 * 60) is False
    assert _now_in_window(23 * 60, 18 * 60, 23 * 60) is False  # end exclusive
    assert _now_in_window(18 * 60, 18 * 60, 23 * 60) is True  # start inclusive


def test_now_in_window_wraps_midnight():
    # 18:00 -> 02:00
    assert _now_in_window(23 * 60, 18 * 60, 2 * 60) is True
    assert _now_in_window(1 * 60, 18 * 60, 2 * 60) is True
    assert _now_in_window(12 * 60, 18 * 60, 2 * 60) is False


def test_timer_schedule_inside_window():
    data = {"daily": [_daily_entry((18, 0), (23, 0))]}
    assert _timer_schedule_is_on(data, datetime(2026, 6, 24, 20, 0)) is True


def test_timer_schedule_outside_window():
    data = {"daily": [_daily_entry((18, 0), (23, 0))]}
    assert _timer_schedule_is_on(data, datetime(2026, 6, 24, 14, 0)) is False


def test_timer_schedule_no_entries_is_indeterminate():
    assert _timer_schedule_is_on({"daily": []}, datetime(2026, 6, 24, 14, 0)) is None
    assert _timer_schedule_is_on({}, datetime(2026, 6, 24, 14, 0)) is None


def test_timer_schedule_ignores_disabled_entries():
    data = {"daily": [_daily_entry((18, 0), (23, 0), enable=False)]}
    # Only entry is disabled -> nothing to evaluate -> indeterminate.
    assert _timer_schedule_is_on(data, datetime(2026, 6, 24, 20, 0)) is None


def test_timer_schedule_multiple_windows():
    data = {
        "daily": [
            _daily_entry((6, 0), (8, 0)),
            _daily_entry((18, 0), (23, 0)),
        ]
    }
    assert _timer_schedule_is_on(data, datetime(2026, 6, 24, 7, 0)) is True
    assert _timer_schedule_is_on(data, datetime(2026, 6, 24, 20, 0)) is True
    assert _timer_schedule_is_on(data, datetime(2026, 6, 24, 12, 0)) is False


def test_timer_schedule_weekdays_repetition():
    data = {"daily": [_daily_entry((18, 0), (23, 0), repetition=2)]}
    # Monday 20:00 is inside the window on a week day.
    assert _timer_schedule_is_on(data, _MONDAY) is True
    # Saturday 20:00: a same-day weekdays schedule positively doesn't run on
    # weekends, so the lights are off — not indeterminate (which would have
    # shown the light as on all weekend).
    assert _timer_schedule_is_on(data, _SATURDAY) is False


def test_timer_schedule_weekend_repetition():
    data = {"daily": [_daily_entry((18, 0), (23, 0), repetition=3)]}
    assert _timer_schedule_is_on(data, _SATURDAY) is True
    assert _timer_schedule_is_on(data, _MONDAY) is False


def test_timer_schedule_calendar_event_in_window():
    data = {
        "daily": [],
        "calendar": [_calendar_entry((12, 24), (12, 26), (17, 0), (23, 0))],
    }
    assert _timer_schedule_is_on(data, datetime(2026, 12, 25, 18, 0)) is True
    # Same calendar date but outside the daily time window -> off.
    assert _timer_schedule_is_on(data, datetime(2026, 12, 25, 2, 0)) is False
    # Outside the date range entirely: the event positively isn't running, so
    # a same-day window reports off rather than indeterminate.
    assert _timer_schedule_is_on(data, datetime(2026, 12, 20, 18, 0)) is False


def test_timer_schedule_calendar_wraps_year_end():
    data = {"calendar": [_calendar_entry((12, 31), (1, 1), (17, 0), (23, 0))]}
    assert _timer_schedule_is_on(data, datetime(2027, 1, 1, 18, 0)) is True
    assert _timer_schedule_is_on(data, datetime(2026, 12, 31, 18, 0)) is True


def test_timer_schedule_ignores_disabled_calendar_entries():
    # A disabled calendar event must not be treated as an active on-window,
    # the same way disabled daily entries are skipped.
    data = {
        "daily": [],
        "calendar": [_calendar_entry((12, 24), (12, 26), (17, 0), (23, 0), enable=False)],
    }
    assert _timer_schedule_is_on(data, datetime(2026, 12, 25, 18, 0)) is None


def test_timer_schedule_weekend_window_wraps_midnight():
    # Weekend schedule 22:00 -> 02:00. The lit tail after midnight belongs to
    # the night that started the previous (weekend) day.
    data = {"daily": [_daily_entry((22, 0), (2, 0), repetition=3)]}
    # Sunday 23:00 — head of a weekend night -> on.
    assert _timer_schedule_is_on(data, datetime(2026, 6, 21, 23, 0)) is True
    # Monday 01:00 — tail of Sunday's weekend night -> on (not dropped).
    assert _timer_schedule_is_on(data, datetime(2026, 6, 22, 1, 0)) is True
    # Monday 23:00 — Monday is not a weekend night, so the schedule isn't
    # running -> indeterminate, not a spurious on.
    assert _timer_schedule_is_on(data, datetime(2026, 6, 22, 23, 0)) is None


def test_timer_schedule_weekday_window_wraps_midnight():
    # Weekday schedule 22:00 -> 02:00. Saturday 01:00 is the tail of Friday's
    # (week day) night, so the lights are on.
    data = {"daily": [_daily_entry((22, 0), (2, 0), repetition=2)]}
    assert _timer_schedule_is_on(data, datetime(2026, 6, 27, 1, 0)) is True
    # Saturday 23:00 is a weekend night -> schedule not running -> indeterminate.
    assert _timer_schedule_is_on(data, datetime(2026, 6, 27, 23, 0)) is None


def test_timer_schedule_everyday_window_wraps_midnight():
    data = {"daily": [_daily_entry((22, 0), (2, 0))]}
    assert _timer_schedule_is_on(data, datetime(2026, 6, 24, 1, 0)) is True
    assert _timer_schedule_is_on(data, datetime(2026, 6, 24, 12, 0)) is False


def test_timer_schedule_zero_length_window_is_indeterminate():
    # A blank/all-day slot (start == end) must not flip the light to off.
    data = {"daily": [_daily_entry((0, 0), (0, 0))]}
    assert _timer_schedule_is_on(data, datetime(2026, 6, 24, 20, 0)) is None
    # A real window alongside a zero-length one still evaluates normally.
    data = {
        "daily": [
            _daily_entry((0, 0), (0, 0)),
            _daily_entry((18, 0), (23, 0)),
        ]
    }
    assert _timer_schedule_is_on(data, datetime(2026, 6, 24, 14, 0)) is False
    assert _timer_schedule_is_on(data, datetime(2026, 6, 24, 20, 0)) is True


async def test_timer_mode_shows_off_when_schedule_off(hass, mock_api):
    """Timer mode with the lights outside their on-window must report OFF.

    Regression test for #10: the device keeps switchState=2 (timer) even after
    the schedule turns the lights off, so HA must derive off from the schedule.
    """
    data = _timer_device([_daily_entry((18, 0), (23, 0))])
    with patch(
        "custom_components.trimlight_edge.light.dt_util.now",
        return_value=datetime(2026, 6, 24, 14, 0),
    ):
        await _setup_integration(
            hass, mock_api,
            coordinator_data=data,
            entry_id="test_entry_timer_off",
            unique_id="test_client_id_timer_off",
        )
        state = hass.states.get(_entity_id())
    assert state.state == STATE_OFF


async def test_timer_mode_shows_on_when_schedule_on(hass, mock_api):
    """Timer mode with the lights inside their on-window must report ON."""
    data = _timer_device([_daily_entry((18, 0), (23, 0))])
    with patch(
        "custom_components.trimlight_edge.light.dt_util.now",
        return_value=datetime(2026, 6, 24, 20, 0),
    ):
        await _setup_integration(
            hass, mock_api,
            coordinator_data=data,
            entry_id="test_entry_timer_on",
            unique_id="test_client_id_timer_on",
        )
        state = hass.states.get(_entity_id())
    assert state.state == STATE_ON


async def test_timer_mode_falls_back_to_on_without_schedule(hass, mock_api):
    """Timer mode with no usable schedule must keep the previous on behaviour."""
    data = _timer_device([])
    with patch(
        "custom_components.trimlight_edge.light.dt_util.now",
        return_value=datetime(2026, 6, 24, 14, 0),
    ):
        await _setup_integration(
            hass, mock_api,
            coordinator_data=data,
            entry_id="test_entry_timer_nosched",
            unique_id="test_client_id_timer_nosched",
        )
        state = hass.states.get(_entity_id())
    assert state.state == STATE_ON


async def test_timer_mode_stale_detail_falls_back_to_on(hass, mock_api):
    """A stale (carried-forward) schedule must not be trusted to report OFF.

    While a detail fetch is failing the schedule is last-known, not live, so
    timer mode reverts to the safe "on" reading instead of deriving off from a
    schedule that may no longer match the device.
    """
    data = _timer_device([_daily_entry((18, 0), (23, 0))])
    data[MOCK_DEVICE_ID]["_detail_stale"] = True
    with patch(
        "custom_components.trimlight_edge.light.dt_util.now",
        return_value=datetime(2026, 6, 24, 14, 0),  # outside the on-window
    ):
        await _setup_integration(
            hass, mock_api,
            coordinator_data=data,
            entry_id="test_entry_timer_stale",
            unique_id="test_client_id_timer_stale",
        )
        state = hass.states.get(_entity_id())
    assert state.state == STATE_ON


async def test_effect_list_populated(hass, mock_api):
    """All saved effects should appear in the effect_list attribute."""
    await _setup_integration(hass, mock_api)
    state = hass.states.get(_entity_id())
    effect_list = state.attributes.get("effect_list", [])
    assert "NEW YEAR" in effect_list
    assert "INDEPENDENCE DAY" in effect_list


async def test_effect_list_skips_unnamed_effects(hass, mock_api):
    """Malformed effects without a name must not break the entity state."""
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    data = {
        MOCK_DEVICE_ID: {
            **device,
            "effects": [*device["effects"], {"id": 3}],
        }
    }
    await _setup_integration(
        hass, mock_api,
        coordinator_data=data,
        entry_id="test_entry_unnamed",
        unique_id="test_client_id_unnamed",
    )
    state = hass.states.get(_entity_id())
    assert state.attributes["effect_list"] == ["NEW YEAR", "INDEPENDENCE DAY"]


def _command_order(mock_api):
    """Return the names of the commands sent to the controller, in order."""
    return [
        c[0] for c in mock_api.mock_calls
        if c[0] in ("set_switch_state", "save_effect", "view_effect")
    ]


async def test_plain_turn_on_always_powers_on(hass, mock_api):
    """A plain turn_on must power the device on even when HA thinks it is on.

    Regression test: HA's belief comes from a poll up to 30 seconds old, or
    from optimistic state, so trusting it meant a plain turn_on could send
    nothing at all. Users saw the lights stay off while HA showed them on,
    and only picking an effect or a colour actually turned them on.

    The power-on is all a light that is already on is sent, though. Viewing
    the effect HA has for it again would restart its animation, put a
    brightness dimmed in the Trimlight app back to the saved value, and pin
    one member of a running rotation.
    """
    await _setup_integration(hass, mock_api)
    await hass.services.async_call(
        "light", "turn_on", {"entity_id": _entity_id()}, blocking=True
    )
    mock_api.set_switch_state.assert_called_once_with(MOCK_DEVICE_ID, 1)
    mock_api.view_effect.assert_not_called()
    mock_api.save_effect.assert_not_called()


async def test_plain_turn_on_while_off_reactivates_the_last_effect(hass, mock_api):
    """A plain turn_on must tell the controller what to show, not just power on.

    Regression test: a plain turn_on only set switchState=MANUAL and trusted
    the controller to resume its last pattern. On real hardware the cloud
    accepted that, Home Assistant showed the light on, and the strip stayed
    dark; a brightness change did not help either, and only selecting an
    effect lit it. Selecting an effect is the same power-on followed by
    view_effect, so a plain turn_on now ends the same way.

    The effect is the one the controller last showed rather than the first in
    the list: forcing the first one is what once left strips on a wrong or
    static pattern.
    """
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    independence_day = device["effects"][1]
    off_data = {
        MOCK_DEVICE_ID: {
            **device,
            "switchState": 0,
            "currentEffect": {
                k: v for k, v in independence_day.items() if k not in ("id", "name")
            },
        }
    }
    await _setup_integration(
        hass, mock_api,
        coordinator_data=off_data,
        entry_id="test_entry_plain_off",
        unique_id="test_client_id_plain_off",
    )
    await hass.services.async_call(
        "light", "turn_on", {"entity_id": _entity_id()}, blocking=True
    )
    mock_api.set_switch_state.assert_called_once_with(MOCK_DEVICE_ID, 1)
    mock_api.view_effect.assert_called_once_with(MOCK_DEVICE_ID, 2)
    mock_api.save_effect.assert_not_called()
    # Power on first: switching to MANUAL afterwards would make the controller
    # fall back to whatever it has persisted, overriding the effect.
    assert _command_order(mock_api) == ["set_switch_state", "view_effect"]
    state = hass.states.get(_entity_id())
    assert state.state == STATE_ON
    assert state.attributes.get(ATTR_EFFECT) == "INDEPENDENCE DAY"


async def test_turn_on_with_effect(hass, mock_api):
    """Turn on with ATTR_EFFECT should call view_effect with the correct ID."""
    await _setup_integration(hass, mock_api)
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": _entity_id(), ATTR_EFFECT: "INDEPENDENCE DAY"},
        blocking=True,
    )
    mock_api.view_effect.assert_called_with(MOCK_DEVICE_ID, 2)


async def test_turn_on_with_effect_publishes_effect_immediately(hass, mock_api):
    """The active effect must be reflected in HA state as soon as the call returns.

    Regression test: the effect name used to lag one selection behind because
    state was only written before the effect was activated.
    """
    await _setup_integration(hass, mock_api)
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": _entity_id(), ATTR_EFFECT: "INDEPENDENCE DAY"},
        blocking=True,
    )
    state = hass.states.get(_entity_id())
    assert state.attributes.get("effect") == "INDEPENDENCE DAY"


async def test_turn_on_effect_while_off_powers_on_then_activates(hass, mock_api):
    """Activating an effect on an off device must power on, then view the effect."""
    off_data = {
        MOCK_DEVICE_ID: {**MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID], "switchState": 0}
    }
    await _setup_integration(
        hass, mock_api,
        coordinator_data=off_data,
        entry_id="test_entry_effect_off",
        unique_id="test_client_id_effect_off",
    )
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": _entity_id(), ATTR_EFFECT: "INDEPENDENCE DAY"},
        blocking=True,
    )
    # Power on must happen before the effect is activated, otherwise MANUAL
    # would override it with the device's persisted effect.
    mock_api.set_switch_state.assert_called_once_with(MOCK_DEVICE_ID, 1)
    mock_api.view_effect.assert_called_once_with(MOCK_DEVICE_ID, 2)
    ordered = [
        c[0] for c in mock_api.mock_calls
        if c[0] in ("set_switch_state", "view_effect")
    ]
    assert ordered == ["set_switch_state", "view_effect"]


async def test_turn_on_with_color(hass, mock_api):
    """Turn on with ATTR_HS_COLOR should save and view a color effect."""
    await _setup_integration(hass, mock_api)
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": _entity_id(), ATTR_HS_COLOR: (0.0, 100.0)},
        blocking=True,
    )
    # Should save_effect with the color and then view_effect.
    mock_api.save_effect.assert_called_once()
    save_args = mock_api.save_effect.call_args
    payload = save_args[0][1]
    assert payload["name"] == HA_COLOR_EFFECT_NAME
    # Regression test for #23: the cloud accepts only 0 (built-in) and
    # 1 (custom) and rejects the 2 that used to be sent with error 12008.
    assert payload["category"] == EFFECT_CATEGORY_CUSTOM == 1
    assert payload["mode"] == 0
    assert payload["pixels"][0]["color"] == 16711680  # pure red

    mock_api.view_effect.assert_called_with(MOCK_DEVICE_ID, 99)


async def test_turn_on_with_brightness(hass, mock_api):
    """Turn on with ATTR_BRIGHTNESS should save the color effect with that brightness."""
    await _setup_integration(hass, mock_api)
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": _entity_id(), ATTR_BRIGHTNESS: 128},
        blocking=True,
    )
    mock_api.save_effect.assert_called_once()
    save_args = mock_api.save_effect.call_args
    assert save_args[0][1]["brightness"] == 128


async def test_turn_off(hass, mock_api):
    """Turn off should call set_switch_state with OFF."""
    await _setup_integration(hass, mock_api)
    await hass.services.async_call(
        "light", "turn_off", {"entity_id": _entity_id()}, blocking=True
    )
    mock_api.set_switch_state.assert_called_once_with(MOCK_DEVICE_ID, 0)


async def test_color_change_always_repaints(hass, mock_api):
    """Every solid-color change must re-activate the slot so the device repaints.

    Regression test: changing from one solid color to another (same slot) used
    to call save_effect only, which updates the stored values but does not make
    the controller repaint — the new color was silently ignored on the device
    while HA state showed it. Each change must call view_effect too.
    """
    await _setup_integration(hass, mock_api)

    # First color — should call both save_effect and view_effect.
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": _entity_id(), ATTR_HS_COLOR: (0.0, 100.0)},
        blocking=True,
    )
    assert mock_api.view_effect.call_count == 1
    assert mock_api.save_effect.call_count == 1

    # Second color — same slot, but must still re-activate to repaint.
    mock_api.view_effect.reset_mock()
    mock_api.save_effect.reset_mock()
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": _entity_id(), ATTR_HS_COLOR: (120.0, 100.0)},
        blocking=True,
    )
    assert mock_api.save_effect.call_count == 1
    assert mock_api.view_effect.call_count == 1


async def test_color_recovers_after_stale_effect_id(hass, mock_api):
    """A failed save (e.g. slot deleted in the app) must not break color forever."""
    await _setup_integration(hass, mock_api)

    # First color set — caches slot id 99.
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": _entity_id(), ATTR_HS_COLOR: (0.0, 100.0)},
        blocking=True,
    )
    assert mock_api.save_effect.call_args[0][1]["id"] == -1

    # Slot deleted on the device — the cloud answers with a result code, which
    # surfaces to the caller instead of reporting a silent success.
    mock_api.save_effect.side_effect = TrimlightApiError(
        "API error 12004: effect not found", code=12004
    )
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "light",
            "turn_on",
            {"entity_id": _entity_id(), ATTR_HS_COLOR: (120.0, 100.0)},
            blocking=True,
        )
    assert mock_api.save_effect.call_args[0][1]["id"] == 99

    # Next attempt should create a new slot and activate it.
    mock_api.save_effect.side_effect = None
    mock_api.save_effect.return_value = {"id": 123}
    mock_api.view_effect.reset_mock()
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": _entity_id(), ATTR_HS_COLOR: (240.0, 100.0)},
        blocking=True,
    )
    assert mock_api.save_effect.call_args[0][1]["id"] == -1
    mock_api.view_effect.assert_called_once_with(MOCK_DEVICE_ID, 123)


# --------------------------------------------------------------------------- #
# Command failure handling, brightness routing, availability, late devices    #
# --------------------------------------------------------------------------- #


async def test_transient_save_failure_keeps_the_colour_slot(hass, mock_api):
    """A timeout must not make the next colour pick create a second slot.

    Regression test: the cached slot id used to be dropped on any error,
    including a transport failure that says nothing about whether the slot
    still exists. With no poll in between there is no way to re-resolve it by
    name, so the retry created a duplicate "HA Color" effect — the
    duplicate-name condition that breaks the cloud's parsing.
    """
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_transient", unique_id="test_client_id_transient",
    )
    await hass.services.async_call(
        "light", "turn_on",
        {"entity_id": _entity_id(), ATTR_HS_COLOR: (0.0, 100.0)}, blocking=True,
    )
    assert mock_api.save_effect.call_args[0][1]["id"] == -1

    # A transport failure carries no API result code.
    mock_api.save_effect.side_effect = TrimlightApiError(
        "Request to /path failed: TimeoutError"
    )
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "light", "turn_on",
            {"entity_id": _entity_id(), ATTR_HS_COLOR: (120.0, 100.0)},
            blocking=True,
        )

    mock_api.save_effect.side_effect = None
    await hass.services.async_call(
        "light", "turn_on",
        {"entity_id": _entity_id(), ATTR_HS_COLOR: (240.0, 100.0)}, blocking=True,
    )
    # Still the known slot, not a blind create.
    assert mock_api.save_effect.call_args[0][1]["id"] == 99


async def test_turn_off_failure_raises_and_reverts(hass, mock_api):
    """A failed turn_off must raise instead of reporting silent success.

    The optimistic OFF is rolled back so HA keeps showing the true state
    instead of lying for the length of the command cooldown.
    """
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_off_fail",
        unique_id="test_client_id_off_fail",
    )
    mock_api.set_switch_state.side_effect = TrimlightApiError("cloud down")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "light", "turn_off", {"entity_id": _entity_id()}, blocking=True
        )
    assert hass.states.get(_entity_id()).state == STATE_ON


async def test_turn_on_failure_raises_and_reverts(hass, mock_api):
    """A failed power-on must raise and roll the optimistic ON back."""
    off_data = {
        MOCK_DEVICE_ID: {**MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID], "switchState": 0}
    }
    await _setup_integration(
        hass, mock_api,
        coordinator_data=off_data,
        entry_id="test_entry_on_fail",
        unique_id="test_client_id_on_fail",
    )
    mock_api.set_switch_state.side_effect = TrimlightApiError("cloud down")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "light", "turn_on", {"entity_id": _entity_id()}, blocking=True
        )
    assert hass.states.get(_entity_id()).state == STATE_OFF


async def test_unknown_effect_raises_validation_error(hass, mock_api):
    """Activating a nonexistent effect fails the service call up front."""
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_bad_effect",
        unique_id="test_client_id_bad_effect",
    )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "light",
            "turn_on",
            {"entity_id": _entity_id(), ATTR_EFFECT: "DOES NOT EXIST"},
            blocking=True,
        )
    mock_api.view_effect.assert_not_called()
    mock_api.set_switch_state.assert_not_called()


async def test_brightness_only_preserves_running_effect(hass, mock_api):
    """The brightness slider must not replace a running effect with a color.

    Regression test: a brightness-only turn_on used to fall into the color
    branch and overwrite the active saved effect with a solid 'HA Color'
    effect (white, on a fresh entity).
    """
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_bri_effect",
        unique_id="test_client_id_bri_effect",
    )
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": _entity_id(), ATTR_EFFECT: "NEW YEAR"},
        blocking=True,
    )
    mock_api.save_effect.reset_mock()
    mock_api.view_effect.reset_mock()

    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": _entity_id(), ATTR_BRIGHTNESS: 100},
        blocking=True,
    )
    payload = mock_api.save_effect.call_args[0][1]
    assert payload["name"] == "NEW YEAR"
    assert payload["brightness"] == 100
    state = hass.states.get(_entity_id())
    assert state.attributes.get("effect") == "NEW YEAR"
    assert state.attributes.get("brightness") == 100


async def test_turn_on_effect_with_brightness_applies_both(hass, mock_api):
    """Effect + brightness in one call applies the brightness to that effect."""
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_effect_bri",
        unique_id="test_client_id_effect_bri",
    )
    await hass.services.async_call(
        "light",
        "turn_on",
        {
            "entity_id": _entity_id(),
            ATTR_EFFECT: "INDEPENDENCE DAY",
            ATTR_BRIGHTNESS: 42,
        },
        blocking=True,
    )
    payload = mock_api.save_effect.call_args[0][1]
    assert payload["name"] == "INDEPENDENCE DAY"
    assert payload["brightness"] == 42
    # A custom effect is re-saved with its pixel pattern intact.
    expected_pixels = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]["effects"][1]["pixels"]
    assert payload["pixels"] == expected_pixels
    state = hass.states.get(_entity_id())
    assert state.attributes.get("effect") == "INDEPENDENCE DAY"
    assert state.attributes.get("brightness") == 42


# A built-in (category 0) effect as the device reports it: the pattern is
# identified by ``mode`` and sized by ``pixelLen``/``reverse``. There is no
# ``pixels`` array, unlike the custom (category 1) effects in the fixture.
_BUILTIN_EFFECT = {
    "id": 3,
    "name": "Green Cyan Wave",
    "category": EFFECT_CATEGORY_BUILTIN,
    "mode": 3,
    "speed": 100,
    "brightness": 255,
    "pixelLen": 30,
    "reverse": False,
}


def _with_builtin_effect():
    """Coordinator data with a built-in effect saved alongside the custom ones."""
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    return {
        MOCK_DEVICE_ID: {
            **device,
            "effects": [*device["effects"], _BUILTIN_EFFECT],
        }
    }


async def test_builtin_effect_with_brightness_resaves_pixel_len(hass, mock_api):
    """Re-saving a built-in effect must forward its pixelLen/reverse fields.

    Regression test for #18: effect + brightness on a built-in effect failed
    with "API error 20000: The parameter [pixelLen] is required" because the
    save payload only forwarded ``pixels``, which built-in effects don't have.
    """
    await _setup_integration(
        hass, mock_api,
        coordinator_data=_with_builtin_effect(),
        entry_id="test_entry_builtin_bri",
        unique_id="test_client_id_builtin_bri",
    )
    await hass.services.async_call(
        "light",
        "turn_on",
        {
            "entity_id": _entity_id(),
            ATTR_EFFECT: "Green Cyan Wave",
            ATTR_BRIGHTNESS: 204,
        },
        blocking=True,
    )
    mock_api.save_effect.assert_called_once()
    payload = mock_api.save_effect.call_args[0][1]
    assert payload == {
        "id": 3,
        "name": "Green Cyan Wave",
        "category": EFFECT_CATEGORY_BUILTIN,
        "mode": 3,
        "speed": 100,
        "pixelLen": 30,
        "reverse": False,
        "brightness": 204,
    }
    mock_api.view_effect.assert_called_once_with(MOCK_DEVICE_ID, 99)
    state = hass.states.get(_entity_id())
    assert state.attributes.get("effect") == "Green Cyan Wave"
    assert state.attributes.get("brightness") == 204


async def test_brightness_only_on_builtin_effect_resaves_pixel_len(hass, mock_api):
    """The brightness slider on a running built-in effect re-saves it intact."""
    await _setup_integration(
        hass, mock_api,
        coordinator_data=_with_builtin_effect(),
        entry_id="test_entry_builtin_slider",
        unique_id="test_client_id_builtin_slider",
    )
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": _entity_id(), ATTR_EFFECT: "Green Cyan Wave"},
        blocking=True,
    )
    # Plain activation only views the effect; nothing to re-save yet.
    mock_api.save_effect.assert_not_called()

    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": _entity_id(), ATTR_BRIGHTNESS: 100},
        blocking=True,
    )
    payload = mock_api.save_effect.call_args[0][1]
    assert payload["name"] == "Green Cyan Wave"
    assert payload["brightness"] == 100
    assert payload["pixelLen"] == 30
    assert payload["reverse"] is False
    assert "pixels" not in payload


def test_effect_category_derived_from_effect_shape():
    """The save category comes from the effect's shape, not the reported number.

    Regression test for #23: devices have reported custom effects as
    category 2, which the cloud rejects on save (only 0 built-in / 1 custom
    are valid), so re-saving such an effect for a brightness change failed.
    """
    custom = {"category": 2, "pixels": [{"index": 0, "count": 1, "color": 255}]}
    builtin = {"category": 1, "pixelLen": 30, "reverse": False}
    assert _effect_category(custom) == EFFECT_CATEGORY_CUSTOM
    assert _effect_category(builtin) == EFFECT_CATEGORY_BUILTIN
    # Already-correct numbering is left as is.
    assert _effect_category({**custom, "category": 1}) == EFFECT_CATEGORY_CUSTOM
    assert _effect_category({**builtin, "category": 0}) == EFFECT_CATEGORY_BUILTIN
    # An ambiguous shape (both markers, or neither) falls back to what the
    # device reported, and to nothing when it reported nothing.
    assert _effect_category({"category": 7, "pixels": [{}], "pixelLen": 30}) == 7
    assert _effect_category({"category": 1, "pixels": []}) == 1
    assert _effect_category({"name": "bare"}) is None


def _with_legacy_categories():
    """Coordinator data whose effects use the old 1=built-in / 2=custom numbering."""
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    return {
        MOCK_DEVICE_ID: {
            **device,
            "effects": [
                {**device["effects"][1], "category": 2},
                {**_BUILTIN_EFFECT, "category": 1},
            ],
        }
    }


async def test_resave_sends_category_the_cloud_accepts(hass, mock_api):
    """Re-saving an effect for a brightness change never echoes a rejected category.

    Regression test for #23: with the device reporting the old numbering, a
    brightness change on a saved effect forwarded category 2 (custom) or
    1 (built-in, which the cloud now reads as custom) and failed with 12008.
    """
    await _setup_integration(
        hass, mock_api,
        coordinator_data=_with_legacy_categories(),
        entry_id="test_entry_legacy_cat",
        unique_id="test_client_id_legacy_cat",
    )
    await hass.services.async_call(
        "light",
        "turn_on",
        {
            "entity_id": _entity_id(),
            ATTR_EFFECT: "INDEPENDENCE DAY",
            ATTR_BRIGHTNESS: 42,
        },
        blocking=True,
    )
    payload = mock_api.save_effect.call_args[0][1]
    assert payload["category"] == EFFECT_CATEGORY_CUSTOM
    expected_pixels = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]["effects"][1]["pixels"]
    assert payload["pixels"] == expected_pixels

    await hass.services.async_call(
        "light",
        "turn_on",
        {
            "entity_id": _entity_id(),
            ATTR_EFFECT: "Green Cyan Wave",
            ATTR_BRIGHTNESS: 42,
        },
        blocking=True,
    )
    payload = mock_api.save_effect.call_args[0][1]
    assert payload["category"] == EFFECT_CATEGORY_BUILTIN
    assert payload["pixelLen"] == 30
    assert "pixels" not in payload


def _list_only_data():
    """Coordinator data for a device whose detail fetch has never succeeded."""
    return {MOCK_DEVICE_ID: dict(MOCK_DEVICE_LIST[0])}


async def test_color_without_effect_list_does_not_create_a_slot(hass, mock_api):
    """No "HA Color" effect is created blind while the effect list is unknown.

    Regression test for #22: while the cloud can't parse the device's stored
    data the detail never loads, so there's no telling whether a color slot
    already exists. Creating one anyway could leave duplicate effects on the
    controller, which users report is itself one of the things that breaks
    the cloud's parsing, so the command fails cleanly instead.
    """
    await _setup_integration(
        hass, mock_api,
        coordinator_data=_list_only_data(),
        entry_id="test_entry_no_detail",
        unique_id="test_client_id_no_detail",
    )
    with pytest.raises(HomeAssistantError, match="has not loaded"):
        await hass.services.async_call(
            "light",
            "turn_on",
            {"entity_id": _entity_id(), ATTR_HS_COLOR: (0.0, 100.0)},
            blocking=True,
        )
    # The optimistic write was rolled back: HA doesn't claim a color applied.
    state = hass.states.get(_entity_id())
    # A device list carries no switchState, so with no detail the on/off state
    # is genuinely unknown rather than guessed at.
    assert state.state == STATE_UNKNOWN
    assert state.attributes.get(ATTR_EFFECT) is None

    # Brightness alone has nothing to act on either: with no detail there is
    # nothing to re-save but the color slot, and that would repaint the strip.
    # The light is not known to be on, though, so it is still powered on, as
    # it would be by a plain turn-on, before the call fails.
    mock_api.set_switch_state.reset_mock()
    with pytest.raises(HomeAssistantError, match="does not know"):
        await hass.services.async_call(
            "light",
            "turn_on",
            {"entity_id": _entity_id(), ATTR_BRIGHTNESS: 100},
            blocking=True,
        )
    # Twice: a controller that is off drops the first command it is sent, and
    # with no effect to follow the power-on with, a second one stands in.
    assert mock_api.set_switch_state.call_args_list == [call(MOCK_DEVICE_ID, 1)] * 2
    mock_api.save_effect.assert_not_called()
    mock_api.view_effect.assert_not_called()
    # The power-on landed, so the light is on, as the error itself says. Still
    # no effect is claimed for it.
    state = hass.states.get(_entity_id())
    assert state.state == STATE_ON
    assert state.attributes.get(ATTR_EFFECT) is None


async def test_color_with_known_slot_works_without_effect_list(hass, mock_api):
    """A slot already resolved keeps working even if the detail stops loading."""
    coordinator = await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_known_slot",
        unique_id="test_client_id_known_slot",
    )
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": _entity_id(), ATTR_HS_COLOR: (0.0, 100.0)},
        blocking=True,
    )
    assert mock_api.save_effect.call_args[0][1]["id"] == -1

    coordinator.async_set_updated_data(_list_only_data())
    await hass.async_block_till_done()
    mock_api.save_effect.reset_mock()
    mock_api.view_effect.reset_mock()

    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": _entity_id(), ATTR_HS_COLOR: (120.0, 100.0)},
        blocking=True,
    )
    assert mock_api.save_effect.call_args[0][1]["id"] == 99
    mock_api.view_effect.assert_called_once_with(MOCK_DEVICE_ID, 99)


async def test_unavailable_when_cloud_update_fails(hass, mock_api):
    """A failing coordinator update must mark the entity unavailable."""
    coordinator = await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_cloud_down",
        unique_id="test_client_id_cloud_down",
    )
    assert hass.states.get(_entity_id()).state == STATE_ON

    coordinator.last_update_success = False
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get(_entity_id()).state == STATE_UNAVAILABLE


async def test_new_device_added_after_setup(hass, mock_api):
    """A device that appears in a later poll gets an entity without reload."""
    coordinator = await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_late_device",
        unique_id="test_client_id_late_device",
    )
    assert hass.states.get("light.back_yard") is None

    new_device = {
        **MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID],
        "deviceId": "device_late",
        "name": "Back Yard",
    }
    coordinator.async_set_updated_data(
        {**coordinator.data, "device_late": new_device}
    )
    await hass.async_block_till_done()
    assert hass.states.get("light.back_yard") is not None


async def test_restores_state_after_restart(hass, mock_api):
    """Effect, color, and brightness survive an HA restart via restore."""
    mock_restore_cache(
        hass,
        [
            State(
                _entity_id(),
                STATE_ON,
                {
                    ATTR_EFFECT: "NEW YEAR",
                    ATTR_HS_COLOR: [120.0, 100.0],
                    ATTR_BRIGHTNESS: 42,
                },
            )
        ],
    )
    # Detail is carried forward and flagged stale, which is what happens while
    # a detail fetch is failing: there is nothing live to contradict the cache.
    stale = {
        MOCK_DEVICE_ID: {**MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID], "_detail_stale": True}
    }
    await _setup_integration(
        hass, mock_api, coordinator_data=stale,
        entry_id="test_entry_restore",
        unique_id="test_client_id_restore",
    )
    # With no live detail to contradict it, the restored state stands.
    state = hass.states.get(_entity_id())
    assert state.attributes.get(ATTR_EFFECT) == "NEW YEAR"
    assert state.attributes.get(ATTR_BRIGHTNESS) == 42
    assert tuple(state.attributes.get(ATTR_HS_COLOR)) == (120.0, 100.0)


async def test_device_state_beats_a_stale_restore(hass, mock_api):
    """What the controller reports now wins over values saved before a restart.

    The lights can be changed from the Trimlight app while Home Assistant is
    down, so a restored brightness or colour can be simply wrong. The restore
    is only a fallback for what the controller does not report.
    """
    mock_restore_cache(
        hass,
        [
            State(
                _entity_id(),
                STATE_ON,
                {
                    ATTR_EFFECT: "INDEPENDENCE DAY",
                    ATTR_HS_COLOR: [240.0, 100.0],
                    ATTR_BRIGHTNESS: 42,
                },
            )
        ],
    )
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_restore_live",
        unique_id="test_client_id_restore_live",
    )
    state = hass.states.get(_entity_id())
    # The fixture's controller reports NEW YEAR running at brightness 255.
    assert state.attributes.get(ATTR_EFFECT) == "NEW YEAR"
    assert state.attributes.get(ATTR_BRIGHTNESS) == 255


# --------------------------------------------------------------------------- #
# Review regressions: stale brightness, null effect lists, startup state       #
# --------------------------------------------------------------------------- #


async def test_brightness_back_to_reported_value_still_resaves(hass, mock_api):
    """Setting brightness back to what the device last reported must re-save.

    The effects list in coordinator data only refreshes on the next poll, so
    right after a brightness change it still carries the old value. Comparing
    the requested brightness against that stale value skipped the re-save, so
    255 -> 100 -> 255 within one poll interval left the device at 100 while
    HA showed 255.
    """
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_stale_bri",
        unique_id="test_client_id_stale_bri",
    )
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": _entity_id(), ATTR_EFFECT: "NEW YEAR", ATTR_BRIGHTNESS: 100},
        blocking=True,
    )
    assert mock_api.save_effect.call_args[0][1]["brightness"] == 100
    mock_api.save_effect.reset_mock()

    # No poll has run: the fixture still reports NEW YEAR at brightness 255.
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": _entity_id(), ATTR_BRIGHTNESS: 255},
        blocking=True,
    )
    mock_api.save_effect.assert_called_once()
    payload = mock_api.save_effect.call_args[0][1]
    assert payload["name"] == "NEW YEAR"
    assert payload["brightness"] == 255


async def test_null_effect_list_does_not_break_the_entity(hass, mock_api):
    """A device reporting its effects as null is a loaded device with none.

    The effect list used to be iterated as is, so a null broke every state
    write and the entity never appeared. Picking a color must still work:
    the detail did load, there is simply no slot yet to reuse.
    """
    data = {
        MOCK_DEVICE_ID: {**MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID], "effects": None}
    }
    await _setup_integration(
        hass, mock_api,
        coordinator_data=data,
        entry_id="test_entry_null_effects",
        unique_id="test_client_id_null_effects",
    )
    state = hass.states.get(_entity_id())
    assert state is not None
    assert state.state == STATE_ON
    assert state.attributes.get("effect_list") == []

    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": _entity_id(), ATTR_HS_COLOR: (0.0, 100.0)},
        blocking=True,
    )
    assert mock_api.save_effect.call_args[0][1]["id"] == -1
    mock_api.view_effect.assert_called_once_with(MOCK_DEVICE_ID, 99)


async def test_brightness_reflects_device_at_setup(hass, mock_api):
    """The entity shows the device's brightness from the start, not 255."""
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    data = {
        MOCK_DEVICE_ID: {
            **device,
            "currentEffect": {**device["currentEffect"], "brightness": 100},
        }
    }
    await _setup_integration(
        hass, mock_api,
        coordinator_data=data,
        entry_id="test_entry_setup_bri",
        unique_id="test_client_id_setup_bri",
    )
    assert hass.states.get(_entity_id()).attributes.get(ATTR_BRIGHTNESS) == 100


async def test_first_polls_sync_on_a_freshly_booted_host(hass, mock_api):
    """Polls must be applied before any command, whatever the monotonic clock says.

    time.monotonic() is typically time since boot. The cooldown used 0.0 as
    "no command yet", so on a host up for less than the cooldown every poll in
    that window looked like it was inside a cooldown and was ignored.
    """
    with patch("custom_components.trimlight_edge.light.time") as time_mock:
        time_mock.monotonic.return_value = 10.0
        coordinator = await _setup_integration(
            hass, mock_api,
            entry_id="test_entry_young_clock",
            unique_id="test_client_id_young_clock",
        )
        assert hass.states.get(_entity_id()).state == STATE_ON

        coordinator.async_set_updated_data(
            {MOCK_DEVICE_ID: {**MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID], "switchState": 0}}
        )
        await hass.async_block_till_done()
        assert hass.states.get(_entity_id()).state == STATE_OFF


# --------------------------------------------------------------------------- #
# Reading the running effect and its colour back from the device              #
# --------------------------------------------------------------------------- #


def test_api_colour_round_trips():
    """The inverse conversion must return the hue and saturation sent."""
    for hs in ((0.0, 100.0), (120.0, 100.0), (240.0, 100.0), (30.0, 50.0)):
        assert _api_color_to_hs(_hs_to_api_color(hs)) == pytest.approx(hs, abs=0.75)
    assert _api_color_to_hs(0xFF0000) == pytest.approx((0.0, 100.0), abs=0.01)
    assert _api_color_to_hs(0x00FF00) == pytest.approx((120.0, 100.0), abs=0.01)


def test_running_colour_only_for_a_solid_pattern():
    """A multi-colour pattern has no single colour to report."""
    solid = {"pixels": [{"index": 0, "count": 1, "color": 0xFF0000},
                        {"index": 1, "count": 0, "color": 0}]}
    assert _running_color(solid) == 0xFF0000
    multi = {"pixels": [{"index": 0, "count": 5, "color": 0xFF0000},
                        {"index": 1, "count": 5, "color": 0x0000FF}]}
    assert _running_color(multi) is None
    assert _running_color({}) is None
    assert _running_color({"pixels": []}) is None


def test_match_running_effect_needs_an_unambiguous_answer():
    """Content matching identifies the running effect, but never guesses."""
    custom = {"id": 1, "name": "NEW YEAR", "category": 1, "mode": 0, "speed": 127,
              "brightness": 255, "pixels": [{"index": 0, "count": 1, "color": 9}]}
    builtin = {"id": 3, "name": "Wave", "category": 0, "mode": 3, "speed": 100,
               "brightness": 255, "pixelLen": 30, "reverse": False}
    effects = [custom, builtin]

    # A controller that reports no id still identifies itself by content.
    running = {k: v for k, v in custom.items() if k not in ("id", "name")}
    assert _match_running_effect(running, effects) is custom
    running_builtin = {k: v for k, v in builtin.items() if k not in ("id", "name")}
    assert _match_running_effect(running_builtin, effects) is builtin

    # Two effects identical apart from their name are not guessed between.
    twin = {**custom, "id": 7, "name": "NEW YEAR copy"}
    assert _match_running_effect(running, [custom, twin]) is None

    # Nothing recognisable, and an empty list, both mean "do not know".
    assert _match_running_effect({"category": 1, "mode": 9}, effects) is None
    assert _match_running_effect(running, []) is None

    # An id is used directly when the controller does report one.
    assert _match_running_effect({"id": 3}, effects) is builtin


async def test_running_effect_is_recovered_from_the_device(hass, mock_api):
    """HA learns what is running from currentEffect, with no id reported.

    This is what keeps a later brightness-only command from falling through to
    the colour slot and repainting the strip.
    """
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_identify", unique_id="test_client_id_identify",
    )
    state = hass.states.get(_entity_id())
    assert state.attributes.get(ATTR_EFFECT) == "NEW YEAR"

    # So a brightness-only command re-saves that effect rather than a colour.
    await hass.services.async_call(
        "light", "turn_on",
        {"entity_id": _entity_id(), ATTR_BRIGHTNESS: 90}, blocking=True,
    )
    payload = mock_api.save_effect.call_args[0][1]
    assert payload["name"] == "NEW YEAR"
    assert payload["brightness"] == 90


async def test_colour_picker_follows_the_device(hass, mock_api):
    """The colour shown is the one on the strip, not the last one HA sent."""
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    data = {
        MOCK_DEVICE_ID: {
            **device,
            "currentEffect": {
                **device["currentEffect"],
                "pixels": [
                    {"index": 0, "count": 1, "color": 0x00FF00, "disable": False},
                    *[{"index": i, "count": 0, "color": 0, "disable": False}
                      for i in range(1, 30)],
                ],
            },
        }
    }
    await _setup_integration(
        hass, mock_api, coordinator_data=data,
        entry_id="test_entry_colourback", unique_id="test_client_id_colourback",
    )
    hs = hass.states.get(_entity_id()).attributes.get(ATTR_HS_COLOR)
    assert tuple(hs) == pytest.approx((120.0, 100.0), abs=0.01)


async def test_selecting_an_effect_shows_its_brightness_at_once(hass, mock_api):
    """Activating an effect adopts its stored brightness, so HA must show it.

    Measured against a real controller once both the cloud shadow and the
    entity had settled: selecting an effect stored at 120 left the controller
    reporting 120. Without this, the slider keeps the previous value until the
    optimistic window expires and a poll lands, up to about 90 seconds.
    """
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    data = {
        MOCK_DEVICE_ID: {
            **device,
            "effects": [
                device["effects"][0],
                {**device["effects"][1], "brightness": 120},
            ],
        }
    }
    await _setup_integration(
        hass, mock_api, coordinator_data=data,
        entry_id="test_entry_fxbright", unique_id="test_client_id_fxbright",
    )
    await hass.services.async_call(
        "light", "turn_on",
        {"entity_id": _entity_id(), ATTR_EFFECT: "INDEPENDENCE DAY"}, blocking=True,
    )
    state = hass.states.get(_entity_id())
    assert state.attributes.get(ATTR_EFFECT) == "INDEPENDENCE DAY"
    assert state.attributes.get(ATTR_BRIGHTNESS) == 120


# --------------------------------------------------------------------------- #
# Turning on must leave the strip lit, whatever HA knows about it             #
# --------------------------------------------------------------------------- #

# A currentEffect that matches none of the saved effects, so Home Assistant
# cannot tell what the strip was showing.
_UNMATCHED_CURRENT_EFFECT = {
    "category": 1,
    "mode": 0,
    "speed": 127,
    "brightness": 255,
    "pixels": [
        {"index": i, "count": 0, "color": 0, "disable": False} for i in range(30)
    ],
}


def _unidentified_device(*, switch_state=0, **overrides):
    """Coordinator data for a device whose last effect HA cannot identify."""
    return {
        MOCK_DEVICE_ID: {
            **MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID],
            "switchState": switch_state,
            "currentEffect": _UNMATCHED_CURRENT_EFFECT,
            **overrides,
        }
    }


async def _turn_on(hass, **service_data):
    await hass.services.async_call(
        "light", "turn_on", {"entity_id": _entity_id(), **service_data},
        blocking=True,
    )


async def _turn_off(hass):
    await hass.services.async_call(
        "light", "turn_off", {"entity_id": _entity_id()}, blocking=True
    )


class _ControllerThatDoesNotResume:
    """Stands in for the controller behind the original report.

    It accepts a switch from off to MANUAL but shows nothing until an effect
    is activated. Switching it off darkens it. MANUAL sent to a controller
    that is already in manual mode changes nothing, which is what sending it
    ahead of every command has relied on since 1.3.0.
    """

    def __init__(self):
        self.switch_state = 0
        self.showing = None  # The effect id on the strip; None while dark.
        self.stored_brightness = {}  # What each saved effect was last saved at.

    def attach(self, mock_api):
        mock_api.set_switch_state.side_effect = self._set_switch_state
        mock_api.view_effect.side_effect = self._view_effect
        mock_api.save_effect.side_effect = self._save_effect

    async def _set_switch_state(self, device_id, state):
        if state != self.switch_state:
            self.showing = None
        self.switch_state = state

    async def _view_effect(self, device_id, effect_id):
        self.showing = effect_id

    async def _save_effect(self, device_id, payload):
        effect_id = 99 if payload["id"] == -1 else payload["id"]
        self.stored_brightness[effect_id] = payload["brightness"]
        return {"id": effect_id}


async def test_reported_sequence_lights_a_controller_that_does_not_resume(
    hass, mock_api
):
    """The original report, step by step, must end with the strip lit each time.

    "I turned it on and it said it was on but didn't go on, I changed the
    brightness and it still didn't go on, but once I changed the effect it
    finally came on." Home Assistant did not know the effect, as after a
    restart while the lights were off.
    """
    controller = _ControllerThatDoesNotResume()
    controller.attach(mock_api)
    await _setup_integration(
        hass, mock_api, coordinator_data=_unidentified_device(),
        entry_id="test_entry_report", unique_id="test_client_id_report",
    )

    # Step one used to leave the strip dark while HA showed the light on.
    await _turn_on(hass)
    assert hass.states.get(_entity_id()).state == STATE_ON
    assert controller.showing is not None

    # Step two used to be refused, because HA did not know the effect, so it
    # sent nothing. Here the turn-on above has settled what is showing.
    await _turn_on(hass, **{ATTR_BRIGHTNESS: 100})
    assert controller.showing is not None
    assert controller.stored_brightness[controller.showing] == 100

    await _turn_on(hass, **{ATTR_EFFECT: "INDEPENDENCE DAY"})
    assert controller.showing == 2

    # And the round trip that follows: off, then on again, brings it back.
    await _turn_off(hass)
    assert controller.showing is None
    await _turn_on(hass)
    assert controller.showing == 2

    # A turn_on of the light once it is lit leaves it as it is.
    await _turn_on(hass)
    assert controller.showing == 2


def test_scheduled_effect_ids_rank_the_likeliest_first():
    """The timer's effects come back most relevant first, for a Monday 20:00."""
    lit_now = {**_daily_entry((18, 0), (23, 0)), "effectId": 5}
    later_today = {**_daily_entry((21, 0), (23, 0)), "effectId": 6}
    weekend_only = {**_daily_entry((18, 0), (23, 0), repetition=3), "effectId": 7}
    disabled = {**_daily_entry((18, 0), (23, 0), enable=False), "effectId": 8}
    event_lit_now = {
        **_calendar_entry((6, 1), (6, 30), (19, 0), (22, 0)), "effectId": 9
    }
    event_other_season = {
        **_calendar_entry((12, 1), (12, 25), (17, 0), (23, 0)), "effectId": 10
    }
    data = {
        "daily": [weekend_only, later_today, lit_now, disabled],
        "calendar": [event_other_season, event_lit_now],
    }
    # Open windows first (the calendar event ahead of the daily entry), then
    # what else runs today, then daily entries for other days. A disabled
    # entry and an event outside its date range are not candidates at all.
    assert _scheduled_effect_ids(data, _MONDAY) == [9, 5, 6, 7]


def test_scheduled_effect_ids_survive_malformed_schedules():
    """Entries the schedule maths cannot read are skipped, not fatal."""
    assert _scheduled_effect_ids({}, _MONDAY) == []
    data = {"daily": None, "calendar": ["junk", {"enable": True}, {"effectId": None}]}
    assert _scheduled_effect_ids(data, _MONDAY) == []


def test_scheduled_effect_ids_expand_the_combined_effect():
    """A schedule running the combined effect stands for the effects in it.

    The API fixes the combined effect's id at 200 (docs section 16). It is a
    rotation through saved effects, not a saved effect itself, so the id on
    its own would match nothing and the schedule would be passed over.
    """
    rotating = {**_daily_entry((18, 0), (23, 0)), "effectId": 200}
    single = {**_daily_entry((21, 0), (23, 0)), "effectId": 6}
    data = {
        "daily": [single, rotating],
        "combinedEffect": {"effectIds": [4, 2, 9], "interval": 5},
    }
    # The rotation is lit at 20:00, so its effects lead, in playing order.
    assert _scheduled_effect_ids(data, _MONDAY) == [4, 2, 9, 6]
    # With nothing saying what the rotation holds, the entry contributes
    # nothing rather than an id that names no effect.
    for combined in (None, {}, {"effectIds": None}):
        assert _scheduled_effect_ids(
            {"daily": [single, rotating], "combinedEffect": combined}, _MONDAY
        ) == [6]


async def test_turn_on_with_unknown_effect_uses_the_timer_schedule(hass, mock_api):
    """When HA has no idea what was showing, the timer's effect is shown.

    Regression test for the case the original report most likely hit: Home
    Assistant had been restarted while the lights were off, so it no longer
    knew the effect, and the power-on alone left the strip dark. The schedule
    is the one place the device says which pattern the lights are meant to
    show, so it beats the first effect in the list.
    """
    data = _unidentified_device(
        daily=[{**_daily_entry((18, 0), (23, 0)), "effectId": 2}]
    )
    await _setup_integration(
        hass, mock_api, coordinator_data=data,
        entry_id="test_entry_sched_fx", unique_id="test_client_id_sched_fx",
    )
    assert hass.states.get(_entity_id()).state == STATE_OFF

    await _turn_on(hass)

    assert _command_order(mock_api) == ["set_switch_state", "view_effect"]
    mock_api.view_effect.assert_called_once_with(MOCK_DEVICE_ID, 2)
    state = hass.states.get(_entity_id())
    assert state.state == STATE_ON
    # HA now knows what is showing, so it can show it and act on it.
    assert state.attributes.get(ATTR_EFFECT) == "INDEPENDENCE DAY"


async def test_turn_on_with_unknown_effect_uses_the_scheduled_rotation(
    hass, mock_api
):
    """A timer running the combined effect still decides what turn-on shows.

    The schedule names id 200, the rotation, which is not a saved effect. The
    first effect in the rotation that Home Assistant can name is shown, here
    skipping an id the device no longer has.
    """
    data = _unidentified_device(
        daily=[{**_daily_entry((18, 0), (23, 0)), "effectId": 200}],
        combinedEffect={"effectIds": [41, 2, 1], "interval": 5},
    )
    await _setup_integration(
        hass, mock_api, coordinator_data=data,
        entry_id="test_entry_rotation_fx", unique_id="test_client_id_rotation_fx",
    )
    await _turn_on(hass)

    mock_api.view_effect.assert_called_once_with(MOCK_DEVICE_ID, 2)
    state = hass.states.get(_entity_id())
    assert state.attributes.get(ATTR_EFFECT) == "INDEPENDENCE DAY"


async def test_turn_on_with_unknown_effect_falls_back_to_first_saved(hass, mock_api):
    """With no schedule either, the first effect HA can name beats a dark strip."""
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    data = _unidentified_device(
        # An effect with no name cannot be shown in HA, and one with no id
        # cannot be activated, so neither is a candidate.
        effects=[{"id": 7}, {"name": "No id"}, *device["effects"]],
    )
    await _setup_integration(
        hass, mock_api, coordinator_data=data,
        entry_id="test_entry_first_fx", unique_id="test_client_id_first_fx",
    )
    await _turn_on(hass)

    assert _command_order(mock_api) == ["set_switch_state", "view_effect"]
    mock_api.view_effect.assert_called_once_with(MOCK_DEVICE_ID, 1)
    assert hass.states.get(_entity_id()).attributes.get(ATTR_EFFECT) == "NEW YEAR"


async def test_plain_turn_on_leaves_an_unidentified_running_pattern_alone(
    hass, mock_api
):
    """A light that is already on with a pattern HA cannot name keeps it.

    The strip may be showing something played from the Trimlight app that was
    never saved. An automation calling turn_on on a light that is already on
    must not replace that with an effect picked for it.
    """
    await _setup_integration(
        hass, mock_api, coordinator_data=_unidentified_device(switch_state=1),
        entry_id="test_entry_keep_fx", unique_id="test_client_id_keep_fx",
    )
    assert hass.states.get(_entity_id()).state == STATE_ON

    await _turn_on(hass)

    assert _command_order(mock_api) == ["set_switch_state"]
    assert hass.states.get(_entity_id()).attributes.get(ATTR_EFFECT) is None


async def test_turn_on_does_not_put_a_remembered_effect_over_what_is_showing(
    hass, mock_api
):
    """What HA remembers must not replace what an already-on light is showing.

    HA identified NEW YEAR, then an unsaved pattern was started from the
    Trimlight app. HA cannot name it, so it goes on showing NEW YEAR as the
    effect. An automation calling turn_on on that light must not treat the
    stale name as what to show and bring NEW YEAR back.
    """
    coordinator = await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_stale_fx", unique_id="test_client_id_stale_fx",
    )
    assert hass.states.get(_entity_id()).attributes.get(ATTR_EFFECT) == "NEW YEAR"

    # A poll reports the app's pattern, which the API documentation says
    # carries id -1 while it is an unsaved preview.
    preview = _unidentified_device(switch_state=1)
    preview[MOCK_DEVICE_ID]["currentEffect"] = {**_UNMATCHED_CURRENT_EFFECT, "id": -1}
    coordinator.async_set_updated_data(preview)
    await hass.async_block_till_done()
    state = hass.states.get(_entity_id())
    assert state.state == STATE_ON
    assert state.attributes.get(ATTR_EFFECT) == "NEW YEAR"

    await _turn_on(hass)

    assert _command_order(mock_api) == ["set_switch_state"]


async def test_failed_reactivation_is_retried_by_the_next_turn_on(hass, mock_api):
    """An "on" left by a turn-on that showed nothing is not taken as settled.

    The re-activation is best-effort, so when it fails HA still shows the
    light on. That is exactly the state in which a turn-on sends the power-on
    alone, so without a note that the re-activation is still owed, repeating
    the turn-on would never try again and the strip would stay dark until the
    light was switched off and on.
    """
    controller = _ControllerThatDoesNotResume()
    controller.attach(mock_api)
    await _setup_integration(
        hass, mock_api, coordinator_data=_unidentified_device(),
        entry_id="test_entry_owed", unique_id="test_client_id_owed",
    )
    mock_api.view_effect.side_effect = TrimlightApiError(
        "Request to /path failed: TimeoutError"
    )
    await _turn_on(hass)  # Succeeds: the power-on landed.
    assert hass.states.get(_entity_id()).state == STATE_ON
    assert controller.showing is None

    controller.attach(mock_api)  # The cloud answers again.
    mock_api.reset_mock()
    await _turn_on(hass)
    assert _command_order(mock_api) == ["set_switch_state", "view_effect"]
    assert controller.showing == 1

    # Now that the strip was told what to show, "on" means on again.
    mock_api.reset_mock()
    await _turn_on(hass)
    assert _command_order(mock_api) == ["set_switch_state"]
    assert controller.showing == 1


async def test_resume_keeps_the_brightness_home_assistant_set(hass, mock_api):
    """Turning back on must not publish a brightness older than HA's own.

    The stored brightness of an effect is read from the last poll, so right
    after HA re-saved the effect it is out of date. Slider to 100, off, on
    used to leave HA showing the old 255 while the controller had 100, and
    the next colour pick then sent that 255 to the controller.
    """
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_keep_bri", unique_id="test_client_id_keep_bri",
    )
    await _turn_on(hass, **{ATTR_BRIGHTNESS: 100})
    await _turn_off(hass)
    await _turn_on(hass)

    state = hass.states.get(_entity_id())
    assert state.attributes.get(ATTR_EFFECT) == "NEW YEAR"
    assert state.attributes.get(ATTR_BRIGHTNESS) == 100

    await _turn_on(hass, **{ATTR_HS_COLOR: (0.0, 100.0)})
    assert mock_api.save_effect.call_args[0][1]["brightness"] == 100


async def test_resume_shows_the_stored_brightness_after_dimming_outside_ha(
    hass, mock_api
):
    """Turning back on shows the brightness the controller goes back to.

    NEW YEAR is saved at 255 and was dimmed to 50 from the Trimlight app, so
    HA shows 50. Activating the effect puts the strip back at the saved 255,
    and HA has to say so: left at 50, the slider was wrong until a poll landed
    after the cooldown, and a colour picked in that window was sent at 50.
    """
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    data = {
        MOCK_DEVICE_ID: {
            **device,
            "currentEffect": {**device["currentEffect"], "brightness": 50},
        }
    }
    await _setup_integration(
        hass, mock_api, coordinator_data=data,
        entry_id="test_entry_dimmed", unique_id="test_client_id_dimmed",
    )
    assert hass.states.get(_entity_id()).attributes.get(ATTR_BRIGHTNESS) == 50

    await _turn_off(hass)
    await _turn_on(hass)
    assert hass.states.get(_entity_id()).attributes.get(ATTR_BRIGHTNESS) == 255


async def test_reselecting_the_running_effect_shows_its_stored_brightness(
    hass, mock_api
):
    """Activating the effect that is already running publishes its brightness too."""
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    data = {
        MOCK_DEVICE_ID: {
            **device,
            "currentEffect": {**device["currentEffect"], "brightness": 50},
        }
    }
    await _setup_integration(
        hass, mock_api, coordinator_data=data,
        entry_id="test_entry_reselect", unique_id="test_client_id_reselect",
    )
    await _turn_on(hass, **{ATTR_EFFECT: "NEW YEAR"})
    assert hass.states.get(_entity_id()).attributes.get(ATTR_BRIGHTNESS) == 255


async def test_own_brightness_gives_way_to_a_freshly_polled_one(hass, mock_api):
    """What HA saved stops being the newest record once a fresh list arrives.

    HA set NEW YEAR to 100. Long afterwards a poll brings a newly fetched
    list in which it is stored at 180, changed from the Trimlight app, and
    that list is now the one to believe.
    """
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    with patch("custom_components.trimlight_edge.light.time") as time_mock:
        time_mock.monotonic.return_value = 1000.0
        coordinator = await _setup_integration(
            hass, mock_api,
            entry_id="test_entry_own_bri", unique_id="test_client_id_own_bri",
        )
        await _turn_on(hass, **{ATTR_BRIGHTNESS: 100})

        time_mock.monotonic.return_value = 1500.0
        coordinator.async_set_updated_data(
            {
                MOCK_DEVICE_ID: {
                    **device,
                    "effects": [
                        {**device["effects"][0], "brightness": 180},
                        device["effects"][1],
                    ],
                    "currentEffect": {**device["currentEffect"], "brightness": 180},
                }
            }
        )
        await hass.async_block_till_done()
        await _turn_off(hass)
        await _turn_on(hass)

    assert hass.states.get(_entity_id()).attributes.get(ATTR_BRIGHTNESS) == 180


async def test_a_fresh_list_keeps_superseding_after_a_carried_one(hass, mock_api):
    """A save superseded by a fresh list stays superseded.

    HA set NEW YEAR to 100; hours of fresh polls then showed it at 200, set
    from the Trimlight app. The poll in hand when the light is turned back on
    happens to be one that came back without an effects list, so the old list
    was carried over. That must not bring HA's long-superseded 100 back.
    """
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]

    def poll(brightness, **flags):
        return {
            MOCK_DEVICE_ID: {
                **device,
                "effects": [
                    {**device["effects"][0], "brightness": brightness},
                    device["effects"][1],
                ],
                "currentEffect": {**device["currentEffect"], "brightness": brightness},
                **flags,
            }
        }

    with patch("custom_components.trimlight_edge.light.time") as time_mock:
        time_mock.monotonic.return_value = 1000.0
        coordinator = await _setup_integration(
            hass, mock_api,
            entry_id="test_entry_superseded", unique_id="test_client_id_superseded",
        )
        await _turn_on(hass, **{ATTR_BRIGHTNESS: 100})

        for now in (5000.0, 6000.0, 7000.0):
            time_mock.monotonic.return_value = now
            coordinator.async_set_updated_data(poll(200))
            await hass.async_block_till_done()
        await _turn_off(hass)

        time_mock.monotonic.return_value = 9000.0
        coordinator.async_set_updated_data(poll(200, _effects_carried=True, switchState=0))
        await hass.async_block_till_done()
        await _turn_on(hass)

    assert hass.states.get(_entity_id()).attributes.get(ATTR_BRIGHTNESS) == 200


async def test_owed_reactivation_does_not_outlive_its_moment(hass, mock_api):
    """A failed re-activation must not shape a turn-on hours later.

    The note that one is owed makes the next turn-on act as a real one, which
    is right for someone pressing "on" again because the strip stayed dark.
    Kept for good, it made a turn_on long afterwards replace a pattern that
    had since been started from the Trimlight app, on a light that was lit.
    """
    with patch("custom_components.trimlight_edge.light.time") as time_mock:
        time_mock.monotonic.return_value = 1000.0
        coordinator = await _setup_integration(
            hass, mock_api, coordinator_data=_unidentified_device(),
            entry_id="test_entry_owed_old", unique_id="test_client_id_owed_old",
        )
        mock_api.view_effect.side_effect = TrimlightApiError(
            "Request to /path failed: TimeoutError"
        )
        await _turn_on(hass)  # The power-on lands; the re-activation does not.
        mock_api.view_effect.side_effect = None
        await _turn_off(hass)

        # Hours later the strip is lit from the Trimlight app with a pattern
        # HA cannot name, and a poll reports the light on.
        time_mock.monotonic.return_value = 9000.0
        coordinator.async_set_updated_data(_unidentified_device(switch_state=1))
        await hass.async_block_till_done()
        assert hass.states.get(_entity_id()).state == STATE_ON

        mock_api.reset_mock()
        await _turn_on(hass)
        assert _command_order(mock_api) == ["set_switch_state"]
        with pytest.raises(ServiceValidationError, match="cannot tell which effect"):
            await _turn_on(hass, **{ATTR_BRIGHTNESS: 100})
        mock_api.save_effect.assert_not_called()


async def test_turn_on_that_had_nothing_to_show_is_retried(hass, mock_api):
    """A turn-on with no effect to show yet leaves the same note as a failed one.

    Home Assistant started while the detail fetch was failing, so it knew no
    effects and could only power the controller on. Once the effects load, a
    second turn-on has to show one even though HA already shows the light on.
    """
    controller = _ControllerThatDoesNotResume()
    controller.attach(mock_api)
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_list_only_data(),
        entry_id="test_entry_owed_none", unique_id="test_client_id_owed_none",
    )
    await _turn_on(hass)
    assert _command_order(mock_api) == ["set_switch_state", "set_switch_state"]
    assert controller.showing is None

    coordinator.async_set_updated_data(_unidentified_device(switch_state=1))
    await hass.async_block_till_done()
    mock_api.reset_mock()
    await _turn_on(hass)

    assert _command_order(mock_api) == ["set_switch_state", "view_effect"]
    assert controller.showing == 1


async def test_failed_effect_turn_on_from_off_is_retried_by_a_plain_one(
    hass, mock_api
):
    """Any turn-on from off that showed nothing is owed a re-activation.

    Selecting an effect on an off light powers the controller on first. When
    the effect then fails to activate, the next poll reports the light on, and
    a plain turn-on must not take that "on" to mean the strip is lit.
    """
    off_data = {
        MOCK_DEVICE_ID: {**MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID], "switchState": 0}
    }
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=off_data,
        entry_id="test_entry_owed_fx", unique_id="test_client_id_owed_fx",
    )
    mock_api.view_effect.side_effect = TrimlightApiError(
        "Request to /path failed: TimeoutError"
    )
    with pytest.raises(HomeAssistantError):
        await _turn_on(hass, **{ATTR_EFFECT: "INDEPENDENCE DAY"})
    mock_api.view_effect.side_effect = None

    coordinator.async_set_updated_data(MOCK_COORDINATOR_DATA)
    await hass.async_block_till_done()
    assert hass.states.get(_entity_id()).state == STATE_ON

    mock_api.reset_mock()
    await _turn_on(hass)
    assert _command_order(mock_api) == ["set_switch_state", "view_effect"]


async def test_turn_on_while_the_timer_has_the_light_lit_shows_the_effect_again(
    hass, mock_api
):
    """Taking a controller off its timer must not leave a lit strip dark.

    HA shows a light its timer has lit as on, but the power-on a turn_on sends
    is still a change of mode, from timer to manual, and a controller that
    shows nothing after a change of mode until told what to show went dark
    while HA went on showing it on. The effect the controller itself reports
    running is activated again after the power-on.
    """
    controller = _ControllerThatDoesNotResume()
    controller.switch_state = 2
    controller.showing = 1
    controller.attach(mock_api)
    data = _timer_device([_daily_entry((18, 0), (23, 0))])
    with patch(
        "custom_components.trimlight_edge.light.dt_util.now", return_value=_MONDAY
    ):
        await _setup_integration(
            hass, mock_api, coordinator_data=data,
            entry_id="test_entry_timer_lit", unique_id="test_client_id_timer_lit",
        )
        assert hass.states.get(_entity_id()).state == STATE_ON

        await _turn_on(hass)
        assert _command_order(mock_api) == ["set_switch_state", "view_effect"]
        assert controller.showing == 1

        # It is in manual mode now, whatever the last poll still says, so a
        # further turn_on is the power-on alone again.
        mock_api.reset_mock()
        await _turn_on(hass)
        assert _command_order(mock_api) == ["set_switch_state"]
        assert controller.showing == 1


async def test_failed_re_show_under_the_timer_is_retried(hass, mock_api):
    """A re-activation tried after leaving the timer, and failed, is retried.

    The timer has NEW YEAR lit, which HA identifies, so a turn_on shows it
    again after the power-on. When that fails, a controller that shows
    nothing after a change of mode is left dark while HA shows it on, so the
    next turn_on tries again, as it would after a turn-on from off.
    """
    controller = _ControllerThatDoesNotResume()
    controller.switch_state = 2
    controller.showing = 1
    controller.attach(mock_api)
    data = _timer_device([_daily_entry((18, 0), (23, 0))])
    with patch(
        "custom_components.trimlight_edge.light.dt_util.now", return_value=_MONDAY
    ):
        await _setup_integration(
            hass, mock_api, coordinator_data=data,
            entry_id="test_entry_timer_retry", unique_id="test_client_id_timer_retry",
        )
        mock_api.view_effect.side_effect = TrimlightApiError(
            "Request to /path failed: TimeoutError"
        )
        await _turn_on(hass)  # The power-on lands; showing NEW YEAR does not.
        assert controller.showing is None

        controller.attach(mock_api)  # The cloud answers again.
        mock_api.reset_mock()
        await _turn_on(hass)

    assert _command_order(mock_api) == ["set_switch_state", "view_effect"]
    assert controller.showing == 1


async def test_timer_lit_pattern_nothing_could_name_is_never_replaced(
    hass, mock_api
):
    """A second turn_on of a timer-lit light still picks nothing for it.

    The timer has the light showing a pattern HA cannot identify, so a
    turn_on can only power it on. A controller that resumes keeps showing
    something there, and a second turn_on soon after (a scene, a group, a
    double tap) must not replace it with an effect HA picked. A controller
    that goes dark instead is lit again by turning the light off and on.
    """
    controller = _ControllerThatDoesNotResume()
    controller.switch_state = 2
    controller.showing = "pattern from the timer"
    controller.attach(mock_api)
    data = _timer_device([_daily_entry((18, 0), (23, 0))])
    data[MOCK_DEVICE_ID]["currentEffect"] = _UNMATCHED_CURRENT_EFFECT
    with patch(
        "custom_components.trimlight_edge.light.dt_util.now", return_value=_MONDAY
    ):
        await _setup_integration(
            hass, mock_api, coordinator_data=data,
            entry_id="test_entry_timer_dark", unique_id="test_client_id_timer_dark",
        )
        await _turn_on(hass)
        assert _command_order(mock_api) == ["set_switch_state"]

        mock_api.reset_mock()
        await _turn_on(hass)
        assert _command_order(mock_api) == ["set_switch_state"]
        with pytest.raises(ServiceValidationError):
            await _turn_on(hass, **{ATTR_BRIGHTNESS: 100})
        mock_api.save_effect.assert_not_called()

        # Off and on again is a turn-on from off, which does pick an effect:
        # here the one the timer schedule uses.
        await _turn_off(hass)
        mock_api.reset_mock()
        await _turn_on(hass)

    assert _command_order(mock_api) == ["set_switch_state", "view_effect"]
    assert controller.showing == 1


async def test_turn_on_under_the_timer_picks_nothing_for_a_lit_light(
    hass, mock_api
):
    """Only what the controller reports running is shown again, never a guess.

    HA remembers INDEPENDENCE DAY, but the timer has the light showing a
    pattern HA cannot identify. Neither the remembered effect nor a fallback
    may replace it just because a turn_on took the controller off its timer.
    """
    mock_restore_cache(
        hass,
        [State(_entity_id(), STATE_ON, {ATTR_EFFECT: "INDEPENDENCE DAY"})],
    )
    data = _timer_device([_daily_entry((18, 0), (23, 0))])
    data[MOCK_DEVICE_ID]["currentEffect"] = _UNMATCHED_CURRENT_EFFECT
    with patch(
        "custom_components.trimlight_edge.light.dt_util.now", return_value=_MONDAY
    ):
        await _setup_integration(
            hass, mock_api, coordinator_data=data,
            entry_id="test_entry_timer_keep", unique_id="test_client_id_timer_keep",
        )
        state = hass.states.get(_entity_id())
        assert state.state == STATE_ON
        assert state.attributes.get(ATTR_EFFECT) == "INDEPENDENCE DAY"

        await _turn_on(hass)

    assert _command_order(mock_api) == ["set_switch_state"]


# The colour slot as a controller lists it once it exists: solid blue.
_COLOUR_SLOT = {
    "id": 50,
    "name": HA_COLOR_EFFECT_NAME,
    "category": 1,
    "mode": 0,
    "speed": 127,
    "brightness": 255,
    "pixels": [
        {"index": 0, "count": 1, "color": 0x0000FF, "disable": False},
        *[{"index": i, "count": 0, "color": 0, "disable": False} for i in range(1, 30)],
    ],
}


async def test_fallback_never_picks_the_colour_slot(hass, mock_api):
    """The colour slot is not an effect to fall back on.

    HA would show it with whatever colour HA happens to hold, white on a
    fresh start, and the next brightness change would re-save the slot with
    that colour: the strip repainted a colour nobody picked.
    """
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    data = _unidentified_device(effects=[_COLOUR_SLOT, *device["effects"]])
    await _setup_integration(
        hass, mock_api, coordinator_data=data,
        entry_id="test_entry_no_slot", unique_id="test_client_id_no_slot",
    )
    await _turn_on(hass)

    mock_api.view_effect.assert_called_once_with(MOCK_DEVICE_ID, 1)
    assert hass.states.get(_entity_id()).attributes.get(ATTR_EFFECT) == "NEW YEAR"


async def test_colour_slot_alone_is_not_fallen_back_on(hass, mock_api):
    """With nothing but the colour slot saved, the power-on is all there is.

    It goes out twice, since a controller that is off drops the first command
    it is sent and no effect command follows to be the one it acts on.
    """
    data = _unidentified_device(effects=[_COLOUR_SLOT])
    await _setup_integration(
        hass, mock_api, coordinator_data=data,
        entry_id="test_entry_only_slot", unique_id="test_client_id_only_slot",
    )
    await _turn_on(hass)

    assert _command_order(mock_api) == ["set_switch_state", "set_switch_state"]


async def test_brightness_on_the_colour_slot_resaves_the_colour_ha_holds(
    hass, mock_api
):
    """Brightness on a solid colour must keep the colour HA last set.

    The polled copy of the slot lags a colour change by up to one poll, so
    re-saving from it would put the previous colour back on the strip.
    """
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    data = {MOCK_DEVICE_ID: {**device, "effects": [*device["effects"], _COLOUR_SLOT]}}
    await _setup_integration(
        hass, mock_api, coordinator_data=data,
        entry_id="test_entry_slot_bri", unique_id="test_client_id_slot_bri",
    )

    async def save(device_id, payload):
        return {"id": payload["id"]}  # An update keeps the effect's id.

    mock_api.save_effect.side_effect = save
    await _turn_on(hass, **{ATTR_HS_COLOR: (0.0, 100.0)})  # Red; the list says blue.
    mock_api.reset_mock()

    await _turn_on(hass, **{ATTR_BRIGHTNESS: 80})

    payload = mock_api.save_effect.call_args[0][1]
    assert payload["id"] == 50
    assert payload["name"] == HA_COLOR_EFFECT_NAME
    assert payload["brightness"] == 80
    assert payload["pixels"][0]["color"] == 0xFF0000
    mock_api.view_effect.assert_called_once_with(MOCK_DEVICE_ID, 50)


async def test_brightness_from_off_with_nothing_to_show_still_powers_on(
    hass, mock_api
):
    """A brightness that cannot be applied must not stop an off light turning on.

    While the effect list has never loaded (the cloud cannot parse the
    controller's data) there is nothing to apply a brightness to. Turning on
    still works in that state, so a turn-on that also names a brightness sends
    the power-on before it fails, rather than nothing at all.
    """
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(_entity_id(), STATE_OFF),
                {"effect": "NEW YEAR", "hs_color": [0.0, 0.0], "brightness": 255},
            )
        ],
    )
    list_only = {MOCK_DEVICE_ID: {**MOCK_DEVICE_LIST[0], "switchState": 0}}
    await _setup_integration(
        hass, mock_api, coordinator_data=list_only,
        entry_id="test_entry_bri_no_list", unique_id="test_client_id_bri_no_list",
    )
    assert hass.states.get(_entity_id()).state == STATE_OFF

    with pytest.raises(HomeAssistantError, match="could not set its brightness"):
        await _turn_on(hass, **{ATTR_BRIGHTNESS: 100})

    assert _command_order(mock_api) == ["set_switch_state", "set_switch_state"]
    assert mock_api.set_switch_state.call_args_list == [call(MOCK_DEVICE_ID, 1)] * 2
    # The error says the light was turned on, and HA must agree with it.
    state = hass.states.get(_entity_id())
    assert state.state == STATE_ON
    # The brightness that was not applied is not shown as if it had been.
    assert state.attributes.get(ATTR_BRIGHTNESS) == 255


async def test_partly_landed_turn_on_is_not_undone_by_a_lagging_poll(
    hass, mock_api
):
    """A light that was powered on stays on in HA through a poll that lags.

    The brightness could not be applied, but the power-on did land. Like any
    other command that landed, HA holds that state while the cloud catches
    up, rather than letting the next poll, still reporting the light off,
    show it off again.
    """
    data = _unidentified_device(effects=[_COLOUR_SLOT])  # Nothing to fall back on.
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=data,
        entry_id="test_entry_lag", unique_id="test_client_id_lag",
    )
    assert hass.states.get(_entity_id()).state == STATE_OFF

    with pytest.raises(HomeAssistantError, match="could not set its brightness"):
        await _turn_on(hass, **{ATTR_BRIGHTNESS: 100})
    assert hass.states.get(_entity_id()).state == STATE_ON

    coordinator.async_set_updated_data(_unidentified_device(effects=[_COLOUR_SLOT]))
    await hass.async_block_till_done()
    assert hass.states.get(_entity_id()).state == STATE_ON


async def test_brightness_from_off_with_unknown_effect_lights_a_picked_effect(
    hass, mock_api
):
    """Turning an off light on with a brightness lights it even when unknown.

    This used to be refused outright whenever HA did not know the effect,
    which left an automation such as "turn on at 40%" failing with the lights
    off. The light is now turned on with an effect picked the same way a
    plain turn-on picks one. The brightness is not saved into that effect,
    though: the timer runs the same saved effects, often the very one picked,
    so it would change how the timer lights them from then on. The call says
    the brightness was not applied.
    """
    await _setup_integration(
        hass, mock_api,
        coordinator_data=_unidentified_device(
            daily=[{**_daily_entry((18, 0), (23, 0)), "effectId": 2}]
        ),
        entry_id="test_entry_bri_off", unique_id="test_client_id_bri_off",
    )
    with pytest.raises(HomeAssistantError, match="left the brightness"):
        await _turn_on(hass, **{ATTR_BRIGHTNESS: 100})

    assert _command_order(mock_api) == ["set_switch_state", "view_effect"]
    mock_api.view_effect.assert_called_once_with(MOCK_DEVICE_ID, 2)
    mock_api.save_effect.assert_not_called()
    state = hass.states.get(_entity_id())
    assert state.state == STATE_ON
    assert state.attributes.get(ATTR_EFFECT) == "INDEPENDENCE DAY"
    # The brightness the effect is saved with, which is what the strip shows.
    assert state.attributes.get(ATTR_BRIGHTNESS) == 255


async def test_brightness_from_off_applies_to_the_remembered_effect(hass, mock_api):
    """The effect a light was showing before a restart is not a guess.

    "Turn on at 40%" on a light that was off across a restart brings back the
    effect it was showing, at 40%, as it would for any effect HA knew.
    """
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(_entity_id(), STATE_OFF),
                {"effect": "INDEPENDENCE DAY", "hs_color": [0.0, 0.0], "brightness": 255},
            )
        ],
    )
    await _setup_integration(
        hass, mock_api, coordinator_data=_unidentified_device(),
        entry_id="test_entry_bri_known", unique_id="test_client_id_bri_known",
    )
    await _turn_on(hass, **{ATTR_BRIGHTNESS: 100})

    # The effect first, to bring the strip on, and the brightness after it.
    assert _command_order(mock_api) == [
        "set_switch_state", "view_effect",
        "set_switch_state", "save_effect", "view_effect",
    ]
    payload = mock_api.save_effect.call_args[0][1]
    assert payload["name"] == "INDEPENDENCE DAY"
    assert payload["brightness"] == 100
    state = hass.states.get(_entity_id())
    assert state.attributes.get(ATTR_EFFECT) == "INDEPENDENCE DAY"
    assert state.attributes.get(ATTR_BRIGHTNESS) == 100


async def test_brightness_only_is_refused_while_on_with_unknown_effect(
    hass, mock_api
):
    """Brightness alone still cannot be applied to a pattern HA cannot name."""
    await _setup_integration(
        hass, mock_api, coordinator_data=_unidentified_device(switch_state=1),
        entry_id="test_entry_bri_unknown", unique_id="test_client_id_bri_unknown",
    )
    with pytest.raises(ServiceValidationError, match="cannot tell which effect"):
        await _turn_on(hass, **{ATTR_BRIGHTNESS: 100})
    # Refused before anything was sent, the power-on included.
    assert _command_order(mock_api) == []


async def test_brightness_only_is_refused_when_the_effect_was_deleted(
    hass, mock_api
):
    """An effect HA remembers but the device no longer has is an unknown one.

    Regression test: this used to fall through to the colour slot, replacing
    the pattern on the strip with a solid colour because the slider moved.
    """
    mock_restore_cache(
        hass,
        [State(_entity_id(), STATE_ON, {ATTR_EFFECT: "DELETED IN THE APP"})],
    )
    await _setup_integration(
        hass, mock_api, coordinator_data=_unidentified_device(switch_state=1),
        entry_id="test_entry_gone_fx", unique_id="test_client_id_gone_fx",
    )
    assert (
        hass.states.get(_entity_id()).attributes.get(ATTR_EFFECT)
        == "DELETED IN THE APP"
    )
    with pytest.raises(
        ServiceValidationError,
        match="'DELETED IN THE APP' is no longer saved on the controller",
    ):
        await _turn_on(hass, **{ATTR_BRIGHTNESS: 100})
    mock_api.save_effect.assert_not_called()


async def test_refused_reactivation_does_not_fail_the_turn_on(
    hass, mock_api, caplog
):
    """A turn-on whose effect command is refused still turns the light on.

    An effect deleted in the Trimlight app since the last poll, or a cloud
    that cannot read the controller's data, must not make turning on fail.
    The power-on is then sent once more in the effect command's place: a
    controller that is off does nothing with the first command it is sent, so
    unless a second one reaches it the strip stays dark.
    """
    off_data = {
        MOCK_DEVICE_ID: {**MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID], "switchState": 0}
    }
    await _setup_integration(
        hass, mock_api, coordinator_data=off_data,
        entry_id="test_entry_soft_resume", unique_id="test_client_id_soft_resume",
    )
    mock_api.view_effect.side_effect = TrimlightApiError(
        "API error 12004: effect not found", code=12004
    )
    await _turn_on(hass)  # Must not raise.

    assert _command_order(mock_api) == [
        "set_switch_state", "view_effect", "set_switch_state",
    ]
    assert mock_api.set_switch_state.call_args_list == [call(MOCK_DEVICE_ID, 1)] * 2
    assert hass.states.get(_entity_id()).state == STATE_ON
    # It leaves a trace for the controllers that do need the step, with
    # advice that still works once the moment for a retry has passed.
    assert "could not re-activate 'NEW YEAR'" in caplog.text
    assert "turn them off and on again" in caplog.text


async def test_colour_slot_is_resumed_before_a_poll_lists_it(hass, mock_api):
    """Colour, off, on within one poll must bring the colour back.

    The slot was only just created, so the polled effects list does not have
    it yet. Without its cached id a plain turn-on would treat the effect as
    unknown and show some other effect in place of the colour just picked.
    """
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_slot_resume", unique_id="test_client_id_slot_resume",
    )
    await _turn_on(hass, **{ATTR_HS_COLOR: (0.0, 100.0)})
    await _turn_off(hass)
    mock_api.reset_mock()

    await _turn_on(hass)

    assert _command_order(mock_api) == ["set_switch_state", "view_effect"]
    mock_api.view_effect.assert_called_once_with(MOCK_DEVICE_ID, 99)
    state = hass.states.get(_entity_id())
    assert state.attributes.get(ATTR_EFFECT) == HA_COLOR_EFFECT_NAME
    assert tuple(state.attributes.get(ATTR_HS_COLOR)) == (0.0, 100.0)


async def test_colour_slot_outlasts_a_list_that_never_refreshed(hass, mock_api):
    """Time alone does not make a missing colour slot a deleted one.

    If no poll has delivered a list since the colour was picked, the list in
    hand is still the one from before the slot existed, however old it is.
    """
    with patch("custom_components.trimlight_edge.light.time") as time_mock:
        time_mock.monotonic.return_value = 1000.0
        await _setup_integration(
            hass, mock_api,
            entry_id="test_entry_slot_old", unique_id="test_client_id_slot_old",
        )
        await _turn_on(hass, **{ATTR_HS_COLOR: (0.0, 100.0)})  # Creates slot 99.
        await _turn_off(hass)

        time_mock.monotonic.return_value = 5000.0
        mock_api.view_effect.reset_mock()
        await _turn_on(hass)
        mock_api.view_effect.assert_called_once_with(MOCK_DEVICE_ID, 99)


async def test_a_list_fetched_while_the_cloud_catches_up_never_proves_a_slot_gone(
    hass, mock_api
):
    """It is when a list was fetched that counts, not when it is looked at.

    A list fetched 55 seconds after the colour was picked may predate the save
    reaching the cloud, so its lacking the slot proves nothing. It still
    proves nothing a minute later, when a failed refresh hands the same list
    over again and the light is turned on.
    """
    with patch("custom_components.trimlight_edge.light.time") as time_mock:
        time_mock.monotonic.return_value = 1000.0
        coordinator = await _setup_integration(
            hass, mock_api,
            entry_id="test_entry_slot_early", unique_id="test_client_id_slot_early",
        )
        await _turn_on(hass, **{ATTR_HS_COLOR: (0.0, 100.0)})  # Creates slot 99.
        await _turn_off(hass)

        time_mock.monotonic.return_value = 1055.0
        coordinator.async_set_updated_data(_poll_without_the_colour_slot())
        await hass.async_block_till_done()

        time_mock.monotonic.return_value = 1120.0
        coordinator.async_set_updated_data(coordinator.data)
        await hass.async_block_till_done()
        mock_api.view_effect.reset_mock()
        await _turn_on(hass)

    mock_api.view_effect.assert_called_once_with(MOCK_DEVICE_ID, 99)
    assert hass.states.get(_entity_id()).attributes.get(ATTR_EFFECT) == HA_COLOR_EFFECT_NAME


async def test_a_list_delivered_again_unchanged_never_proves_a_slot_gone(
    hass, mock_api
):
    """The same list handed over again is not a list fetched since the save.

    A failed refresh notifies the entity with the data it already had, which
    here is the list from before the colour slot existed. The controller
    reports red running and the light off, so only the list could mislead.
    """
    with patch("custom_components.trimlight_edge.light.time") as time_mock:
        time_mock.monotonic.return_value = 1000.0
        coordinator = await _setup_integration(
            hass, mock_api, coordinator_data=_poll_without_the_colour_slot(),
            entry_id="test_entry_slot_again", unique_id="test_client_id_slot_again",
        )
        await _turn_on(hass, **{ATTR_HS_COLOR: (0.0, 100.0)})  # Creates slot 99.
        await _turn_off(hass)

        time_mock.monotonic.return_value = 2000.0
        coordinator.async_set_updated_data(coordinator.data)
        await hass.async_block_till_done()

        mock_api.view_effect.reset_mock()
        await _turn_on(hass)

    mock_api.view_effect.assert_called_once_with(MOCK_DEVICE_ID, 99)


def _poll_without_the_colour_slot(**flags):
    """Coordinator data as a poll delivers it while red shows from a slot it omits.

    The light is off and its effects list is a newly built one, as a detail
    fetch produces. ``flags`` adds the markers the coordinator sets when the
    list is in fact left over from an earlier poll.
    """
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    red = [
        {"index": 0, "count": 1, "color": 0xFF0000, "disable": False},
        *[{"index": i, "count": 0, "color": 0, "disable": False} for i in range(1, 30)],
    ]
    return {
        MOCK_DEVICE_ID: {
            **device,
            "switchState": 0,
            "effects": list(device["effects"]),
            "currentEffect": {**device["currentEffect"], "pixels": red},
            **flags,
        }
    }


async def test_colour_slot_missing_from_a_fresh_list_is_not_asked_for_forever(
    hass, mock_api
):
    """A colour slot is given up only when a fresh list shows it gone.

    The cached id outlives a slot deleted in the Trimlight app, and asking
    the controller for it would then fail on every turn-on. But a list that
    lacks the slot proves that only if it was fetched afresh, and late enough
    for the cloud to have caught up with the save. A list fetched too soon,
    or carried over because a poll came back without one (controllers have
    been seen to do that), says nothing, and giving the slot up on it put some
    other effect on the strip in place of the colour just picked.
    """
    with patch("custom_components.trimlight_edge.light.time") as time_mock:
        time_mock.monotonic.return_value = 1000.0
        coordinator = await _setup_integration(
            hass, mock_api,
            entry_id="test_entry_slot_gone", unique_id="test_client_id_slot_gone",
        )
        await _turn_on(hass, **{ATTR_HS_COLOR: (0.0, 100.0)})  # Creates slot 99.
        await _turn_off(hass)

        # A fresh list without it, but the cloud may not have caught up yet.
        time_mock.monotonic.return_value = 1030.0
        coordinator.async_set_updated_data(_poll_without_the_colour_slot())
        await hass.async_block_till_done()
        await _turn_on(hass)
        mock_api.view_effect.assert_called_with(MOCK_DEVICE_ID, 99)
        await _turn_off(hass)

        # Much later, but the list is one carried over from an earlier poll.
        time_mock.monotonic.return_value = 1200.0
        coordinator.async_set_updated_data(
            _poll_without_the_colour_slot(_effects_carried=True)
        )
        await hass.async_block_till_done()
        await _turn_on(hass)
        mock_api.view_effect.assert_called_with(MOCK_DEVICE_ID, 99)
        await _turn_off(hass)

        # The same while the detail fetch is failing.
        time_mock.monotonic.return_value = 1400.0
        coordinator.async_set_updated_data(
            _poll_without_the_colour_slot(_detail_stale=True)
        )
        await hass.async_block_till_done()
        await _turn_on(hass)
        mock_api.view_effect.assert_called_with(MOCK_DEVICE_ID, 99)
        await _turn_off(hass)

        # A list fetched afresh, long after the save, and still no slot: it
        # was deleted, so an effect that does exist is shown in its place.
        time_mock.monotonic.return_value = 1600.0
        coordinator.async_set_updated_data(_poll_without_the_colour_slot())
        await hass.async_block_till_done()
        mock_api.view_effect.reset_mock()
        await _turn_on(hass)
        mock_api.view_effect.assert_called_once_with(MOCK_DEVICE_ID, 1)


async def test_refused_reactivation_keeps_the_colour_slot(hass, mock_api):
    """A refusal to show the colour slot must not lead to a second slot.

    The cloud's result codes are generic (the documentation lists little more
    than "Error", and rate limiting answers with one too), so a refusal says
    nothing about whether the slot exists. Forgetting the cached id there made
    the next colour pick create another "HA Color" effect while the first was
    still on the controller, and duplicate names are a known cause of API
    error 12006.
    """
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_slot_kept", unique_id="test_client_id_slot_kept",
    )
    await _turn_on(hass, **{ATTR_HS_COLOR: (0.0, 100.0)})
    assert mock_api.save_effect.call_args[0][1]["id"] == -1  # Slot 99 created.
    await _turn_off(hass)

    mock_api.view_effect.side_effect = TrimlightApiError(
        "API error 20000: request too frequent", code=20000
    )
    await _turn_on(hass)  # The re-activation is refused, and that is swallowed.
    mock_api.view_effect.side_effect = None

    await _turn_on(hass, **{ATTR_HS_COLOR: (120.0, 100.0)})
    assert mock_api.save_effect.call_args[0][1]["id"] == 99


async def test_effect_is_remembered_across_a_restart_while_off(hass, mock_api):
    """Restarting while the lights are off must not forget what they showed.

    Home Assistant stores no effect for a light that is off, so the state it
    restores carries nothing. Outdoor lights are off most of the day, which is
    also when Home Assistant gets restarted, so the effect was routinely
    forgotten: the next turn-on had nothing to re-activate, and brightness
    alone was refused until an effect was picked again.
    """
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(_entity_id(), STATE_OFF),
                {
                    "effect": "INDEPENDENCE DAY",
                    "hs_color": [120.0, 100.0],
                    "brightness": 42,
                },
            )
        ],
    )
    await _setup_integration(
        hass, mock_api, coordinator_data=_unidentified_device(),
        entry_id="test_entry_remember", unique_id="test_client_id_remember",
    )
    await _turn_on(hass)

    # The remembered effect, not one picked because nothing was known.
    mock_api.view_effect.assert_called_once_with(MOCK_DEVICE_ID, 2)
    state = hass.states.get(_entity_id())
    assert state.attributes.get(ATTR_EFFECT) == "INDEPENDENCE DAY"


async def test_remembered_values_stand_in_while_detail_is_stale(hass, mock_api):
    """Colour and brightness saved while off stand in; the effect waits.

    With nothing live to go on, the saved colour and brightness are the best
    values to show. The effect is kept only to bring back when HA turns the
    light on from off: the light has been lit some other way here, so it is
    not claimed as what the strip shows.
    """
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(_entity_id(), STATE_OFF),
                {
                    "effect": "INDEPENDENCE DAY",
                    "hs_color": [120.0, 100.0],
                    "brightness": 42,
                },
            )
        ],
    )
    # Stale detail, as while a detail fetch is failing: nothing live
    # contradicts what was remembered.
    stale = {
        MOCK_DEVICE_ID: {**MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID], "_detail_stale": True}
    }
    await _setup_integration(
        hass, mock_api, coordinator_data=stale,
        entry_id="test_entry_remember_stale",
        unique_id="test_client_id_remember_stale",
    )
    state = hass.states.get(_entity_id())
    assert state.attributes.get(ATTR_EFFECT) is None
    assert state.attributes.get(ATTR_BRIGHTNESS) == 42
    assert tuple(state.attributes.get(ATTR_HS_COLOR)) == (120.0, 100.0)

    # Turned off and on from HA, it is the effect brought back.
    await _turn_off(hass)
    await _turn_on(hass)
    mock_api.view_effect.assert_called_once_with(MOCK_DEVICE_ID, 2)
    assert hass.states.get(_entity_id()).attributes.get(ATTR_EFFECT) == "INDEPENDENCE DAY"


async def test_remembered_effect_is_not_used_for_brightness_on_a_lit_light(
    hass, mock_api
):
    """A brightness change on a light lit since the restart refuses to guess.

    The light was off across a restart, and has since been lit from the
    Trimlight app with a pattern HA cannot identify. The effect it showed
    before the restart is no claim about what it shows now, so a brightness
    change must not re-save that effect over the running pattern.
    """
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(_entity_id(), STATE_OFF),
                {"effect": "NEW YEAR", "hs_color": [0.0, 0.0], "brightness": 255},
            )
        ],
    )
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_unidentified_device(),
        entry_id="test_entry_remember_lit", unique_id="test_client_id_remember_lit",
    )
    coordinator.async_set_updated_data(_unidentified_device(switch_state=1))
    await hass.async_block_till_done()
    assert hass.states.get(_entity_id()).state == STATE_ON

    with pytest.raises(ServiceValidationError, match="cannot tell which effect"):
        await _turn_on(hass, **{ATTR_BRIGHTNESS: 100})
    assert _command_order(mock_api) == []


async def test_remembered_effect_survives_a_second_restart(hass, mock_api):
    """What is remembered is saved again, so two restarts in a row keep it."""
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(_entity_id(), STATE_OFF),
                {"effect": "INDEPENDENCE DAY", "hs_color": [0.0, 0.0], "brightness": 255},
            )
        ],
    )
    await _setup_integration(
        hass, mock_api, coordinator_data=_unidentified_device(),
        entry_id="test_entry_remember_twice", unique_id="test_client_id_remember_twice",
    )
    entity = hass.data["light"].get_entity(_entity_id())
    assert entity.extra_restore_state_data.as_dict()["effect"] == "INDEPENDENCE DAY"


async def test_unusable_remembered_values_are_ignored(hass, mock_api):
    """Saved data of the wrong shape must not break the entity or its state."""
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(_entity_id(), STATE_OFF),
                {"effect": 5, "hs_color": ["red", None], "brightness": True},
            )
        ],
    )
    stale = {
        MOCK_DEVICE_ID: {**MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID], "_detail_stale": True}
    }
    await _setup_integration(
        hass, mock_api, coordinator_data=stale,
        entry_id="test_entry_remember_junk",
        unique_id="test_client_id_remember_junk",
    )
    state = hass.states.get(_entity_id())
    assert state.state == STATE_ON
    assert state.attributes.get(ATTR_EFFECT) is None
    assert state.attributes.get(ATTR_BRIGHTNESS) == 255
    assert tuple(state.attributes.get(ATTR_HS_COLOR)) == (0.0, 0.0)


async def test_last_effect_is_saved_for_restore_even_when_off(hass, mock_api):
    """What the strip showed is handed to Home Assistant to keep, on or off."""
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_extra", unique_id="test_client_id_extra",
    )
    await _turn_on(
        hass, **{ATTR_EFFECT: "INDEPENDENCE DAY", ATTR_BRIGHTNESS: 42}
    )
    await _turn_off(hass)

    # The state itself carries none of it once the light is off...
    state = hass.states.get(_entity_id())
    assert state.state == STATE_OFF
    assert state.attributes.get(ATTR_EFFECT) is None
    assert state.attributes.get(ATTR_BRIGHTNESS) is None

    # ...which is why it is saved alongside.
    entity = hass.data["light"].get_entity(_entity_id())
    saved = entity.extra_restore_state_data.as_dict()
    assert saved["effect"] == "INDEPENDENCE DAY"
    assert saved["brightness"] == 42
    assert len(saved["hs_color"]) == 2


# --------------------------------------------------------------------------- #
# Pre-release review: colour slot, credentials and a stale schedule           #
# --------------------------------------------------------------------------- #


async def test_brightness_on_a_deleted_colour_slot_is_refused(hass, mock_api):
    """A brightness change must not re-create a colour slot deleted in the app.

    The light was showing HA's colour when HA last stopped, and the "HA Color"
    effect has since been deleted in the Trimlight app, which now has the
    strip on a pattern HA cannot identify. Re-saving the slot for a brightness
    change would create a new one and paint the strip a solid colour over the
    running pattern, so the change is refused like any for a deleted effect.
    """
    mock_restore_cache(
        hass,
        [State(_entity_id(), STATE_ON, {ATTR_EFFECT: HA_COLOR_EFFECT_NAME})],
    )
    await _setup_integration(
        hass, mock_api, coordinator_data=_unidentified_device(switch_state=1),
        entry_id="test_entry_slot_deleted", unique_id="test_client_id_slot_deleted",
    )
    assert (
        hass.states.get(_entity_id()).attributes.get(ATTR_EFFECT)
        == HA_COLOR_EFFECT_NAME
    )
    with pytest.raises(ServiceValidationError, match="no longer saved"):
        await _turn_on(hass, **{ATTR_BRIGHTNESS: 100})
    assert _command_order(mock_api) == []


async def test_brightness_from_off_with_an_unresolvable_colour_slot_stays_on(
    hass, mock_api
):
    """A colour slot that cannot be found does not undo the power-on.

    HA remembers its colour, but the effect list has not loaded since the
    restart, so the slot cannot be found and nothing can take the brightness.
    The light is still turned on, as for any effect that cannot be found,
    rather than reported as failing to turn on and shown off again.
    """
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(_entity_id(), STATE_ON, {ATTR_EFFECT: HA_COLOR_EFFECT_NAME}),
                {"effect": HA_COLOR_EFFECT_NAME, "hs_color": [0.0, 100.0], "brightness": 255},
            )
        ],
    )
    list_only = {MOCK_DEVICE_ID: {**MOCK_DEVICE_LIST[0], "switchState": 0}}
    await _setup_integration(
        hass, mock_api, coordinator_data=list_only,
        entry_id="test_entry_slot_unloaded", unique_id="test_client_id_slot_unloaded",
    )
    assert hass.states.get(_entity_id()).state == STATE_OFF

    with pytest.raises(HomeAssistantError, match="could not set its brightness"):
        await _turn_on(hass, **{ATTR_BRIGHTNESS: 100})

    assert _command_order(mock_api) == ["set_switch_state", "set_switch_state"]
    assert hass.states.get(_entity_id()).state == STATE_ON


async def test_rejected_credentials_fail_a_turn_on_that_re_activates(
    hass, mock_api
):
    """Credentials rejected mid turn-on are not swallowed as a minor hiccup.

    A failed re-activation is otherwise only logged, since the power-on has
    landed. Rejected credentials are different: nothing else will work
    either, so the call fails and says why.
    """
    off_data = {
        MOCK_DEVICE_ID: {**MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID], "switchState": 0}
    }
    await _setup_integration(
        hass, mock_api, coordinator_data=off_data,
        entry_id="test_entry_auth_resume", unique_id="test_client_id_auth_resume",
    )
    mock_api.view_effect.side_effect = TrimlightAuthError(
        "API auth error 12001: Invalid API authentication", code=12001
    )
    with pytest.raises(HomeAssistantError, match="12001"):
        await _turn_on(hass)


async def test_fallback_ignores_a_schedule_carried_over_from_a_failing_fetch(
    hass, mock_api
):
    """A schedule kept from before the detail fetch began failing is not used.

    It may no longer be the one on the controller, which is also why the
    on/off state is not derived from it, so the fallback takes the first
    saved effect instead of the effect that old schedule named.
    """
    data = _unidentified_device(
        daily=[{**_daily_entry((18, 0), (23, 0)), "effectId": 2}],
        _detail_stale=True,
    )
    await _setup_integration(
        hass, mock_api, coordinator_data=data,
        entry_id="test_entry_stale_sched", unique_id="test_client_id_stale_sched",
    )
    assert hass.states.get(_entity_id()).state == STATE_OFF

    await _turn_on(hass)

    mock_api.view_effect.assert_called_once_with(MOCK_DEVICE_ID, 1)


async def test_a_list_counts_from_when_it_was_fetched(hass, mock_api):
    """A list is as old as its fetch, however late its update arrives.

    The coordinator stamps each device's detail when it fetches it, and only
    notifies once every device is done, which can be over a minute later if
    another device's fetch keeps timing out. A list fetched before the colour
    was picked must not count as proof the new slot is gone because its
    update arrived late; one fetched well after it does count.
    """
    with patch("custom_components.trimlight_edge.light.time") as time_mock:
        time_mock.monotonic.return_value = 1000.0
        coordinator = await _setup_integration(
            hass, mock_api,
            entry_id="test_entry_fetched_at", unique_id="test_client_id_fetched_at",
        )
        await _turn_on(hass, **{ATTR_HS_COLOR: (0.0, 100.0)})  # Creates slot 99.
        await _turn_off(hass)

        # Fetched just before the save, delivered 65 seconds after it.
        time_mock.monotonic.return_value = 1065.0
        early = _poll_without_the_colour_slot()
        early[MOCK_DEVICE_ID]["_fetched_at"] = 990.0
        coordinator.async_set_updated_data(early)
        await hass.async_block_till_done()
        mock_api.view_effect.reset_mock()
        await _turn_on(hass)
        mock_api.view_effect.assert_called_once_with(MOCK_DEVICE_ID, 99)
        await _turn_off(hass)

        # Fetched well after the save: the slot really is gone.
        time_mock.monotonic.return_value = 1200.0
        late = _poll_without_the_colour_slot()
        late[MOCK_DEVICE_ID]["_fetched_at"] = 1190.0
        coordinator.async_set_updated_data(late)
        await hass.async_block_till_done()
        mock_api.view_effect.reset_mock()
        await _turn_on(hass)
        mock_api.view_effect.assert_called_once_with(MOCK_DEVICE_ID, 1)


async def test_remembered_effect_gives_way_once_another_has_been_seen(
    hass, mock_api
):
    """The effect from before a restart stops counting once HA sees another.

    The light was showing INDEPENDENCE DAY before the restart. Since then HA
    saw NEW YEAR running, which has now been deleted in the Trimlight app.
    INDEPENDENCE DAY is not what the light was last showing any more, so a
    turn-on from off with a brightness must not save that brightness into it.
    """
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(_entity_id(), STATE_OFF),
                {"effect": "INDEPENDENCE DAY", "hs_color": [0.0, 0.0], "brightness": 255},
            )
        ],
    )
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data={MOCK_DEVICE_ID: {**device, "switchState": 1}},
        entry_id="test_entry_remember_seen", unique_id="test_client_id_remember_seen",
    )
    assert hass.states.get(_entity_id()).attributes.get(ATTR_EFFECT) == "NEW YEAR"

    # NEW YEAR deleted in the app and the light switched off there.
    coordinator.async_set_updated_data(
        {
            MOCK_DEVICE_ID: {
                **device,
                "switchState": 0,
                "effects": [device["effects"][1]],
                "currentEffect": _UNMATCHED_CURRENT_EFFECT,
            }
        }
    )
    await hass.async_block_till_done()
    assert hass.states.get(_entity_id()).state == STATE_OFF

    with pytest.raises(HomeAssistantError, match="left the brightness"):
        await _turn_on(hass, **{ATTR_BRIGHTNESS: 100})
    mock_api.save_effect.assert_not_called()


async def test_picked_effect_that_fails_to_show_still_leaves_the_light_on(
    hass, mock_api
):
    """A picked effect for a turn-on with a brightness is shown best-effort.

    The power-on landed, so the light is on, as after a plain turn-on whose
    re-activation failed. The call reports that the effect could not be
    shown, and the next turn-on tries again.
    """
    await _setup_integration(
        hass, mock_api, coordinator_data=_unidentified_device(),
        entry_id="test_entry_picked_fail", unique_id="test_client_id_picked_fail",
    )
    mock_api.view_effect.side_effect = TrimlightApiError(
        "API error 20000: request too frequent", code=20000
    )
    with pytest.raises(HomeAssistantError, match="could not show 'NEW YEAR'"):
        await _turn_on(hass, **{ATTR_BRIGHTNESS: 100})
    assert hass.states.get(_entity_id()).state == STATE_ON
    mock_api.save_effect.assert_not_called()

    mock_api.view_effect.side_effect = None
    mock_api.reset_mock()
    await _turn_on(hass)
    assert _command_order(mock_api) == ["set_switch_state", "view_effect"]


async def test_power_on_lost_in_transit_leaves_a_note(hass, mock_api):
    """A power-on with no answer may still have reached the controller.

    HA reports the failure and shows the light off. If the next poll shows it
    on after all, the strip may be dark, so a turn-on soon after re-activates
    the effect instead of taking that "on" as settled. A power-on the cloud
    rejected outright leaves no such note.
    """
    off_data = {
        MOCK_DEVICE_ID: {**MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID], "switchState": 0}
    }
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=off_data,
        entry_id="test_entry_lost_power", unique_id="test_client_id_lost_power",
    )
    mock_api.set_switch_state.side_effect = TrimlightApiError(
        "Request to /path failed: TimeoutError"
    )
    with pytest.raises(HomeAssistantError):
        await _turn_on(hass)
    assert hass.states.get(_entity_id()).state == STATE_OFF
    mock_api.set_switch_state.side_effect = None

    coordinator.async_set_updated_data(MOCK_COORDINATOR_DATA)  # It did land.
    await hass.async_block_till_done()
    assert hass.states.get(_entity_id()).state == STATE_ON

    mock_api.reset_mock()
    await _turn_on(hass)
    assert _command_order(mock_api) == ["set_switch_state", "view_effect"]


async def test_rejected_power_on_leaves_no_note(hass, mock_api):
    """A power-on the cloud answered with an error did not happen."""
    off_data = {
        MOCK_DEVICE_ID: {**MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID], "switchState": 0}
    }
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=off_data,
        entry_id="test_entry_refused_power", unique_id="test_client_id_refused_power",
    )
    mock_api.set_switch_state.side_effect = TrimlightApiError(
        "API error 10001: Error", code=10001
    )
    with pytest.raises(HomeAssistantError):
        await _turn_on(hass)
    mock_api.set_switch_state.side_effect = None

    # Lit since from the Trimlight app.
    coordinator.async_set_updated_data(MOCK_COORDINATOR_DATA)
    await hass.async_block_till_done()
    mock_api.reset_mock()
    await _turn_on(hass)
    assert _command_order(mock_api) == ["set_switch_state"]


async def test_brightness_refusal_before_the_list_loads_claims_no_deletion(
    hass, mock_api
):
    """An effects list that has not loaded says nothing about deleted effects."""
    mock_restore_cache(
        hass, [State(_entity_id(), STATE_ON, {ATTR_EFFECT: "NEW YEAR"})]
    )
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    no_list = {
        MOCK_DEVICE_ID: {k: v for k, v in device.items() if k != "effects"}
    }
    await _setup_integration(
        hass, mock_api, coordinator_data=no_list,
        entry_id="test_entry_no_list_yet", unique_id="test_client_id_no_list_yet",
    )
    with pytest.raises(ServiceValidationError, match="does not know") as err:
        await _turn_on(hass, **{ATTR_BRIGHTNESS: 100})
    assert "no longer saved" not in str(err.value)


async def test_a_note_gives_way_to_a_change_made_elsewhere(hass, mock_api):
    """A failed turn-on's note does not outlast someone lighting the strip.

    HA's power-on got no answer, so it may have left the strip dark and the
    next turn-on is meant to try again. But the next poll shows the light on
    running a pattern started from the Trimlight app meanwhile, not the one
    the controller reported before. The strip is lit, so a turn_on from HA
    must leave that pattern alone.
    """
    off_data = {
        MOCK_DEVICE_ID: {**MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID], "switchState": 0}
    }
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=off_data,
        entry_id="test_entry_note_elsewhere", unique_id="test_client_id_note_elsewhere",
    )
    mock_api.set_switch_state.side_effect = TrimlightApiError(
        "Request to /path failed: TimeoutError"
    )
    with pytest.raises(HomeAssistantError):
        await _turn_on(hass)
    mock_api.set_switch_state.side_effect = None

    coordinator.async_set_updated_data(_unidentified_device(switch_state=1))
    await hass.async_block_till_done()
    mock_api.reset_mock()
    await _turn_on(hass)

    assert _command_order(mock_api) == ["set_switch_state"]


async def test_a_note_gives_way_to_a_change_seen_during_the_cooldown(
    hass, mock_api
):
    """The same holds while HA still holds its optimistic state.

    The re-activation failed, so the note was left with the cooldown running
    and polls not yet taken into account. A poll in that time still shows
    whether the controller is running something new.
    """
    off_data = {
        MOCK_DEVICE_ID: {**MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID], "switchState": 0}
    }
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=off_data,
        entry_id="test_entry_note_cooldown", unique_id="test_client_id_note_cooldown",
    )
    mock_api.view_effect.side_effect = TrimlightApiError(
        "Request to /path failed: TimeoutError"
    )
    await _turn_on(hass)  # Powered on; re-activating NEW YEAR failed.
    mock_api.view_effect.side_effect = None

    coordinator.async_set_updated_data(_unidentified_device(switch_state=1))
    await hass.async_block_till_done()
    mock_api.reset_mock()
    await _turn_on(hass)

    assert _command_order(mock_api) == ["set_switch_state"]


def test_scheduled_effect_ids_put_a_one_off_entry_after_a_repeating_one():
    """A "today only" entry, which may be left from an old date, ranks last.

    Both entries have their window open now. The one-off is listed first,
    but the everyday entry is the better guess at what these lights show.
    """
    one_off = {**_daily_entry((18, 0), (23, 0), repetition=0), "effectId": 2}
    everyday = {**_daily_entry((18, 0), (23, 0), repetition=1), "effectId": 1}
    assert _scheduled_effect_ids({"daily": [one_off, everyday]}, _MONDAY) == [1, 2]


# --------------------------------------------------------------------------- #
# Turning on from off, the way a controller was measured to need it           #
# --------------------------------------------------------------------------- #
#
# Measured over eight hours on a real controller with scripts/trimlight_lab.py
# (firmware 1.17.75). Once a controller that is off has been asked to report,
# as every poll asks it, it loses what it is sent for some seconds, then does
# nothing with the next command, acts on the one after that, and takes no
# other for a few seconds more. "Power on, show the effect" lit the strip 38
# times of 38. "Power on, save the brightness, show the effect", which is how
# a turn-on with a brightness or a colour used to be sent, lit it 0 times of
# 13. tests/test_measured_controller.py plays whole turn-ons against a
# controller that behaves this way; the tests here pin down each step.


class _Clock:
    """Stands in for the ``time`` module in the light and the coordinator."""

    def __init__(self) -> None:
        self.now = 5000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(pauses):
    """One clock for the light and the coordinator, moved on by their waits.

    Each wait is still noted in ``pauses``. Ask for this ahead of setting the
    integration up, so that everything is stamped by the same clock.
    """
    clock = _Clock()

    async def light_pause(seconds):
        pauses.append(("light", seconds))
        clock.now += seconds

    async def poll_pause(seconds):
        pauses.append(("poll", seconds))
        clock.now += seconds

    with (
        patch("custom_components.trimlight_edge.light.time", clock),
        patch("custom_components.trimlight_edge.coordinator.time", clock),
        patch("custom_components.trimlight_edge.light._pause", light_pause),
        patch("custom_components.trimlight_edge.coordinator._pause", poll_pause),
    ):
        yield clock


def _off(**overrides):
    """Coordinator data for the test device, switched off."""
    return {
        MOCK_DEVICE_ID: {
            **MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID],
            "switchState": 0,
            **overrides,
        }
    }


def _note_commands(mock_api, timeline):
    """Have every command sent to the controller noted in ``timeline``.

    Given the ``pauses`` list, that shows the commands and the waits between
    them in the order they happened.
    """

    async def set_switch_state(device_id, state):
        timeline.append("on" if state == 1 else "off")

    async def view_effect(device_id, effect_id):
        timeline.append(("view", effect_id))

    async def save_effect(device_id, payload):
        timeline.append(("save", payload["id"], payload["brightness"]))
        return {"id": 99 if payload["id"] == -1 else payload["id"]}

    async def preview_effect(device_id, payload):
        timeline.append(("pattern", payload))

    mock_api.set_switch_state.side_effect = set_switch_state
    mock_api.view_effect.side_effect = view_effect
    mock_api.save_effect.side_effect = save_effect
    mock_api.preview_effect.side_effect = preview_effect


async def _poll(hass, coordinator, mock_api, *, switch_state, **detail):
    """Run a poll, a real one, in which the controller reports ``switch_state``."""
    mock_api.get_device.return_value = {
        **MOCK_DEVICE_DETAIL, "switchState": switch_state, **detail
    }
    await coordinator.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)


def _entity(hass):
    """Return the light entity itself, for the few tests that have to reach in."""
    (platform,) = entity_platform.async_get_platforms(hass, DOMAIN)
    return platform.entities[_entity_id()]


def test_waits_are_no_shorter_than_the_ones_measured_to_work():
    """The waits can be longer than what was measured to work, never shorter."""
    # The turn-ons that worked came 8.7 s or more after a request to report;
    # a power-on 2 s after one was lost 41 times of 41.
    assert _REPORT_CLEARANCE >= 8.7
    # A command 3 s behind the one that brought the controller on was
    # dropped, one 5 s behind it was acted on.
    assert _WAKE_SETTLE >= 5.0
    # The turn-ons that worked had no request to report until 3 s after their
    # last command.
    assert _QUIET_AFTER_TURN_ON >= 3.0
    # A report asked for 3 s after a turn-on that worked still said "off";
    # asked for 8 s after it, "on".
    assert _CONFIRM_AFTER >= 8.0
    # A report that can say must come while Home Assistant still holds its
    # own "on" over polled data, and the poll may have to be waited for.
    assert _COMMAND_COOLDOWN >= _CONFIRM_AFTER + UPDATE_INTERVAL
    # The poll is kept away for the whole of the longest turn-on.
    assert _QUIET_LIMIT >= 2 * _REPORT_CLEARANCE + 2 * _WAKE_SETTLE


async def test_effect_and_brightness_from_off_brings_the_strip_on_before_saving(
    hass, mock_api, pauses, clock
):
    """A turn-on with an effect and a brightness lights a strip that was off.

    This is the nightly automation behind the report: ``light.turn_on`` with
    an effect and a brightness, on a light that is off. It used to go out as
    power on, save, show, one straight after the other. The save was then the
    one command the controller acted on, the strip was never told to show
    anything, and it stayed dark while Home Assistant showed it on: 13 times
    of 13 on a real controller. Sent with the effect first and the save once
    the controller has come on, the same turn-on worked 5 times of 5.
    """
    await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_wake", unique_id="test_client_id_wake",
    )
    _note_commands(mock_api, pauses)
    await _turn_on(hass, **{ATTR_EFFECT: "NEW YEAR", ATTR_BRIGHTNESS: 230})

    assert pauses == [
        "on", ("view", 1),
        ("light", _WAKE_SETTLE),
        "on", ("save", 1, 230), ("view", 1),
    ]
    state = hass.states.get(_entity_id())
    assert state.state == STATE_ON
    assert state.attributes.get(ATTR_EFFECT) == "NEW YEAR"
    assert state.attributes.get(ATTR_BRIGHTNESS) == 230


async def test_brightness_on_the_colour_slot_from_off_brings_the_strip_on_first(
    hass, mock_api, pauses, clock
):
    """Brightness alone, on a light that was last showing a solid colour."""
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    data = _off(
        effects=[*device["effects"], _COLOUR_SLOT],
        currentEffect={
            k: v for k, v in _COLOUR_SLOT.items() if k not in ("id", "name")
        },
    )
    await _setup_integration(
        hass, mock_api, coordinator_data=data,
        entry_id="test_entry_wake_slot", unique_id="test_client_id_wake_slot",
    )
    _note_commands(mock_api, pauses)
    await _turn_on(hass, **{ATTR_BRIGHTNESS: 80})

    assert pauses == [
        "on", ("view", 50),
        ("light", _WAKE_SETTLE),
        "on", ("save", 50, 80), ("view", 50),
    ]
    state = hass.states.get(_entity_id())
    assert state.attributes.get(ATTR_EFFECT) == HA_COLOR_EFFECT_NAME
    assert state.attributes.get(ATTR_BRIGHTNESS) == 80


async def test_colour_from_off_brings_the_strip_on_before_saving(
    hass, mock_api, pauses, clock
):
    """A colour picked for a light that is off needs a save, like a brightness.

    The strip is brought on first with what a plain turn-on would show, and
    takes the colour once the controller has come on.
    """
    await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_wake_colour", unique_id="test_client_id_wake_colour",
    )
    _note_commands(mock_api, pauses)
    await _turn_on(hass, **{ATTR_HS_COLOR: (0.0, 100.0)})

    assert pauses == [
        "on", ("view", 1),
        ("light", _WAKE_SETTLE),
        "on", ("save", -1, 255), ("view", 99),
    ]
    state = hass.states.get(_entity_id())
    assert state.state == STATE_ON
    assert state.attributes.get(ATTR_EFFECT) == HA_COLOR_EFFECT_NAME
    assert state.attributes.get(ATTR_HS_COLOR) == (0.0, 100.0)


async def test_colour_from_off_with_nothing_to_bring_the_strip_on_with(
    hass, mock_api, pauses, clock
):
    """With no effect to show first, the save goes first and the colour waits.

    The save is then the command the controller acts on, and it takes no
    other for a few seconds, so the command that shows the colour is held
    back. On a real controller "power on, save, show" lit the strip when the
    commands were 5 s apart, and never when they were not.
    """
    await _setup_integration(
        hass, mock_api, coordinator_data=_off(effects=[], currentEffect=None),
        entry_id="test_entry_wake_bare", unique_id="test_client_id_wake_bare",
    )
    _note_commands(mock_api, pauses)
    await _turn_on(hass, **{ATTR_HS_COLOR: (0.0, 100.0)})

    assert pauses == [
        "on", ("save", -1, 255),
        ("light", _WAKE_SETTLE),
        ("view", 99),
    ]
    assert hass.states.get(_entity_id()).attributes.get(ATTR_EFFECT) == (
        HA_COLOR_EFFECT_NAME
    )


async def test_light_that_is_on_is_sent_its_commands_at_once(
    hass, mock_api, pauses, clock
):
    """None of the waiting applies to a light that is on.

    A controller that is on acted on everything it was sent, whenever it was
    sent, so its commands go out as they always have, and the poll goes on.
    """
    coordinator = await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_on_at_once", unique_id="test_client_id_on_at_once",
    )
    await _poll(hass, coordinator, mock_api, switch_state=1)  # Moments ago.
    pauses.clear()
    _note_commands(mock_api, pauses)

    await _turn_on(hass, **{ATTR_EFFECT: "INDEPENDENCE DAY", ATTR_BRIGHTNESS: 120})
    assert pauses == ["on", ("save", 2, 120), ("view", 2)]

    await _turn_off(hass)
    assert pauses[3:] == ["off"]

    mock_api.get_devices.reset_mock()
    await _poll(hass, coordinator, mock_api, switch_state=0)
    mock_api.get_devices.assert_awaited_once()


async def test_turn_on_from_off_keeps_its_distance_from_the_poll(
    hass, mock_api, pauses, clock
):
    """A turn-on from off waits until the last poll is far enough behind it.

    Every poll asks the controller to report, and a controller that is off
    loses the commands that closely follow such a request: on a real one a
    power-on sent 2 s after it did nothing 41 times of 41. The turn-ons that
    worked came 8.7 s or more after it.
    """
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_clearance", unique_id="test_client_id_clearance",
    )
    await _poll(hass, coordinator, mock_api, switch_state=0)
    clock.now += 0.5  # Two seconds after the request, with the poll's own wait.
    pauses.clear()
    _note_commands(mock_api, pauses)

    await _turn_on(hass)

    assert pauses == [("light", _REPORT_CLEARANCE - 2.0), "on", ("view", 1)]


async def test_turn_on_from_off_does_not_wait_for_a_poll_long_past(
    hass, mock_api, pauses, clock
):
    """With the last request to report far enough back, it goes out at once."""
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_clear", unique_id="test_client_id_clear",
    )
    await _poll(hass, coordinator, mock_api, switch_state=0)
    clock.now += _REPORT_CLEARANCE
    pauses.clear()
    _note_commands(mock_api, pauses)

    await _turn_on(hass)

    assert pauses == ["on", ("view", 1)]


async def test_poll_stays_away_until_a_turn_on_from_off_is_over(
    hass, mock_api, clock
):
    """No poll falls inside a turn-on from off, or straight after it.

    On a real controller a request to report sent between the power-on and
    the effect command left the strip dark. The turn-ons that worked were
    not asked to report until 3 s after their last command.
    """
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_held_off", unique_id="test_client_id_held_off",
    )
    polls_sent = []

    async def view_effect(device_id, effect_id):
        # A poll comes due in the middle of the turn-on.
        await coordinator.async_refresh()
        polls_sent.append(mock_api.get_devices.await_count)

    mock_api.view_effect.side_effect = view_effect
    await _turn_on(hass, **{ATTR_EFFECT: "NEW YEAR", ATTR_BRIGHTNESS: 230})
    assert polls_sent == [0, 0]
    assert coordinator.last_update_success

    clock.now += _QUIET_AFTER_TURN_ON - 0.1
    await coordinator.async_refresh()
    mock_api.get_devices.assert_not_awaited()

    clock.now += 0.2
    await coordinator.async_refresh()
    mock_api.get_devices.assert_awaited_once()
    mock_api.notify_update_shadow.assert_awaited_once_with(MOCK_DEVICE_ID)


async def test_poll_comes_back_after_a_turn_on_that_failed(hass, mock_api, clock):
    """A turn-on that dies half way does not leave the controller unpolled."""
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_held_fail", unique_id="test_client_id_held_fail",
    )
    mock_api.view_effect.side_effect = TrimlightApiError("502 Bad Gateway")
    with pytest.raises(HomeAssistantError):
        await _turn_on(hass, **{ATTR_EFFECT: "NEW YEAR"})

    clock.now += _QUIET_AFTER_TURN_ON + 0.1
    await coordinator.async_refresh()
    mock_api.get_devices.assert_awaited_once()


async def test_command_straight_after_a_turn_on_waits_for_the_controller(
    hass, mock_api, pauses, clock
):
    """What follows a turn-on from off closely is held back until it is taken.

    A controller that has just been brought on takes no other command for a
    few seconds: on a real one a command 3 s behind was dropped, and one 5 s
    behind was acted on. Switching off again or picking an effect straight
    after turning on would otherwise be answered with success and ignored.
    """
    await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_settle", unique_id="test_client_id_settle",
    )
    _note_commands(mock_api, pauses)

    await _turn_on(hass)
    clock.now += 2.0
    await _turn_off(hass)
    assert pauses == ["on", ("view", 1), ("light", _WAKE_SETTLE - 2.0), "off"]

    pauses.clear()
    await _turn_on(hass)
    clock.now += 3.0
    await _turn_on(hass, **{ATTR_EFFECT: "INDEPENDENCE DAY"})
    assert pauses == [
        "on", ("view", 1), ("light", _WAKE_SETTLE - 3.0), "on", ("view", 2),
    ]


async def test_no_wait_once_the_controller_has_had_its_time(
    hass, mock_api, pauses, clock
):
    """A command that comes later, or after a turn-on that waited, goes at once."""
    await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_settled", unique_id="test_client_id_settled",
    )
    _note_commands(mock_api, pauses)

    await _turn_on(hass)
    clock.now += _WAKE_SETTLE
    await _turn_off(hass)
    assert pauses == ["on", ("view", 1), "off"]

    # A turn-on with a brightness has already given the controller its time,
    # between bringing it on and saving.
    pauses.clear()
    await _turn_on(hass, **{ATTR_BRIGHTNESS: 100})
    await _turn_off(hass)
    assert pauses == [
        "on", ("view", 1), ("light", _WAKE_SETTLE),
        "on", ("save", 1, 100), ("view", 1),
        "off",
    ]


async def test_colour_shown_last_still_leaves_the_controller_its_time(
    hass, mock_api, pauses, clock
):
    """When the last command is the one that brings the strip on, the next waits."""
    await _setup_integration(
        hass, mock_api, coordinator_data=_off(effects=[], currentEffect=None),
        entry_id="test_entry_settle_bare", unique_id="test_client_id_settle_bare",
    )
    _note_commands(mock_api, pauses)
    await _turn_on(hass, **{ATTR_HS_COLOR: (0.0, 100.0)})
    pauses.clear()

    await _turn_off(hass)

    assert pauses == [("light", _WAKE_SETTLE), "off"]


# --------------------------------------------------------------------------- #
# Checking that a turn-on took, and sending it once more if it did not        #
# --------------------------------------------------------------------------- #


async def test_turn_on_the_controller_took_is_left_at_that(
    hass, mock_api, pauses, clock
):
    """A report of "on" settles a turn-on, and nothing more is sent."""
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_confirmed", unique_id="test_client_id_confirmed",
    )
    _note_commands(mock_api, pauses)
    await _turn_on(hass)
    pauses.clear()

    clock.now += _CONFIRM_AFTER
    await _poll(hass, coordinator, mock_api, switch_state=1)
    assert pauses == [("poll", SHADOW_SETTLE)]
    assert hass.states.get(_entity_id()).state == STATE_ON

    # Switched off in the Trimlight app a little later: that is not a turn-on
    # that failed, and it is not sent again.
    clock.now += 20.0
    pauses.clear()
    await _poll(hass, coordinator, mock_api, switch_state=0)
    assert pauses == [("poll", SHADOW_SETTLE)]


async def test_turn_on_the_controller_did_not_take_is_sent_once_more(
    hass, mock_api, pauses, clock, caplog
):
    """A turn-on the controller reports it did not take is sent again.

    The cloud answers a command with success whether or not the controller
    acts on it. Home Assistant then showed the light on over a dark strip,
    and nothing put that right. A report asked for once the controller has
    had time to come on now settles it, and if it says the controller is
    still off, the same turn-on goes out again, as one from off.
    """
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_again", unique_id="test_client_id_again",
    )
    _note_commands(mock_api, pauses)
    await _turn_on(hass, **{ATTR_EFFECT: "NEW YEAR", ATTR_BRIGHTNESS: 230})
    pauses.clear()

    clock.now += _CONFIRM_AFTER
    await _poll(hass, coordinator, mock_api, switch_state=0)

    assert pauses == [
        ("poll", SHADOW_SETTLE),
        # Clear of the poll that brought the report.
        ("light", _REPORT_CLEARANCE - SHADOW_SETTLE),
        "on", ("view", 1),
        ("light", _WAKE_SETTLE),
        "on", ("save", 1, 230), ("view", 1),
    ]
    assert "Sending the turn-on again" in caplog.text
    state = hass.states.get(_entity_id())
    assert state.state == STATE_ON
    assert state.attributes.get(ATTR_BRIGHTNESS) == 230


async def test_second_report_of_off_is_taken_at_its_word(
    hass, mock_api, pauses, clock, caplog
):
    """One more try, not a loop: after it, Home Assistant shows what it is told.

    A light switched off elsewhere right after Home Assistant turned it on
    comes back on once at most, and a controller that cannot be turned on
    ends up shown as off.
    """
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_twice", unique_id="test_client_id_twice",
    )
    _note_commands(mock_api, pauses)
    await _turn_on(hass)
    clock.now += _CONFIRM_AFTER
    await _poll(hass, coordinator, mock_api, switch_state=0)
    assert pauses.count("on") == 2  # The turn-on, and the second try at it.
    pauses.clear()

    clock.now += _CONFIRM_AFTER
    await _poll(hass, coordinator, mock_api, switch_state=0)

    assert pauses == [("poll", SHADOW_SETTLE)]
    assert hass.states.get(_entity_id()).state == STATE_OFF
    assert "Showing it as off" in caplog.text

    clock.now += UPDATE_INTERVAL
    await _poll(hass, coordinator, mock_api, switch_state=0)
    assert pauses == [("poll", SHADOW_SETTLE)] * 2


async def test_second_try_that_took_is_left_at_that(hass, mock_api, pauses, clock):
    """The second try is checked like the first, and "on" settles it."""
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_second_ok", unique_id="test_client_id_second_ok",
    )
    _note_commands(mock_api, pauses)
    await _turn_on(hass)
    clock.now += _CONFIRM_AFTER
    await _poll(hass, coordinator, mock_api, switch_state=0)
    pauses.clear()

    clock.now += _CONFIRM_AFTER
    await _poll(hass, coordinator, mock_api, switch_state=1)

    assert pauses == [("poll", SHADOW_SETTLE)]
    assert hass.states.get(_entity_id()).state == STATE_ON


async def test_report_that_cannot_say_yet_is_not_judged(
    hass, mock_api, pauses, clock
):
    """Only a report asked for after the controller had time to come on counts.

    On a real controller a report asked for 3 s after a turn-on that worked
    still said "off", and one asked for 8 s after it said "on". Nor does a
    detail count that was not fetched afresh, or one whose request to report
    never got through: either may only repeat what was reported before.
    """
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_too_soon", unique_id="test_client_id_too_soon",
    )
    _note_commands(mock_api, pauses)
    await _turn_on(hass)
    pauses.clear()

    clock.now += _CONFIRM_AFTER - 0.5
    await _poll(hass, coordinator, mock_api, switch_state=0)

    clock.now += 12.0
    mock_api.get_device.side_effect = TrimlightApiError("502 Bad Gateway")
    await coordinator.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    mock_api.get_device.side_effect = None

    clock.now += 12.0
    mock_api.notify_update_shadow.return_value = False
    await _poll(hass, coordinator, mock_api, switch_state=0)
    mock_api.notify_update_shadow.return_value = True

    assert [step for step in pauses if step[0] != "poll"] == []
    assert hass.states.get(_entity_id()).state == STATE_ON

    # The next one that can say does.
    clock.now += 12.0
    await _poll(hass, coordinator, mock_api, switch_state=0)
    assert pauses.count("on") == 1


async def test_report_after_the_moment_has_passed_is_simply_shown(
    hass, mock_api, pauses, clock
):
    """Once polled data outranks the command again, nothing is sent again."""
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_too_late", unique_id="test_client_id_too_late",
    )
    _note_commands(mock_api, pauses)
    await _turn_on(hass)
    pauses.clear()

    clock.now += _COMMAND_COOLDOWN + 1.0
    await _poll(hass, coordinator, mock_api, switch_state=0)

    assert pauses == [("poll", SHADOW_SETTLE)]
    assert hass.states.get(_entity_id()).state == STATE_OFF


async def test_turning_off_calls_off_the_second_try(hass, mock_api, pauses, clock):
    """A report of "off" after Home Assistant switched the light off is right."""
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_off_after", unique_id="test_client_id_off_after",
    )
    _note_commands(mock_api, pauses)
    await _turn_on(hass)
    clock.now += _WAKE_SETTLE
    await _turn_off(hass)
    pauses.clear()

    clock.now += _CONFIRM_AFTER
    await _poll(hass, coordinator, mock_api, switch_state=0)

    assert pauses == [("poll", SHADOW_SETTLE)]
    assert hass.states.get(_entity_id()).state == STATE_OFF


async def test_turn_on_that_failed_is_not_sent_again(hass, mock_api, pauses, clock):
    """A turn-on that ended in an error was reported to whoever asked for it."""
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_failed_once", unique_id="test_client_id_failed_once",
    )
    mock_api.set_switch_state.side_effect = TrimlightApiError(
        "API error 10008: Device is offline", code=10008
    )
    with pytest.raises(HomeAssistantError):
        await _turn_on(hass)
    _note_commands(mock_api, pauses)
    pauses.clear()

    clock.now += _CONFIRM_AFTER
    await _poll(hass, coordinator, mock_api, switch_state=0)

    assert pauses == [("poll", SHADOW_SETTLE)]


async def test_newest_command_is_the_one_checked_and_sent_again(
    hass, mock_api, pauses, clock
):
    """The check is on what was last asked of the light, timed from then."""
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_newest", unique_id="test_client_id_newest",
    )
    _note_commands(mock_api, pauses)
    await _turn_on(hass)
    clock.now += _CONFIRM_AFTER - 1.0
    await _turn_on(hass, **{ATTR_EFFECT: "INDEPENDENCE DAY"})
    pauses.clear()

    # Late enough for the first turn-on, too soon for the second.
    clock.now += 2.0
    await _poll(hass, coordinator, mock_api, switch_state=0)
    assert pauses == [("poll", SHADOW_SETTLE)]

    clock.now += _CONFIRM_AFTER
    pauses.clear()
    await _poll(hass, coordinator, mock_api, switch_state=0)
    assert pauses == [
        ("poll", SHADOW_SETTLE),
        ("light", _REPORT_CLEARANCE - SHADOW_SETTLE),
        "on", ("view", 2),
    ]


async def test_light_wrongly_held_as_on_is_turned_on_at_the_second_try(
    hass, mock_api, pauses, clock
):
    """A light Home Assistant took for on, and was not, is lit all the same.

    Switched off in the Trimlight app since the last poll, say. The command
    then went out the way it does to a light that is on, which a controller
    that is off does nothing with. The report shows it, and the second try
    is sent as a turn-on from off, whatever Home Assistant believed.
    """
    coordinator = await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_wrongly_on", unique_id="test_client_id_wrongly_on",
    )
    _note_commands(mock_api, pauses)
    await _turn_on(hass, **{ATTR_BRIGHTNESS: 100})
    assert pauses == ["on", ("save", 1, 100), ("view", 1)]
    pauses.clear()

    clock.now += _CONFIRM_AFTER
    await _poll(hass, coordinator, mock_api, switch_state=0)

    assert pauses == [
        ("poll", SHADOW_SETTLE),
        ("light", _REPORT_CLEARANCE - SHADOW_SETTLE),
        "on", ("view", 1),
        ("light", _WAKE_SETTLE),
        "on", ("save", 1, 100), ("view", 1),
    ]


async def test_second_try_gives_way_to_a_command_sent_meanwhile(
    hass, mock_api, pauses, clock
):
    """What the light was asked to do last wins over a second try at the past.

    The second try has to wait its turn like any command. If another one got
    in first, the light is doing what that one asked, and the old turn-on is
    not sent over it.
    """
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_gives_way", unique_id="test_client_id_gives_way",
    )
    _note_commands(mock_api, pauses)
    await _turn_on(hass, **{ATTR_EFFECT: "NEW YEAR"})
    clock.now += _CONFIRM_AFTER
    pauses.clear()

    entity = _entity(hass)
    await entity._command_lock.acquire()  # A command is being sent...
    newer = asyncio.ensure_future(_turn_off(hass))  # ...with another behind it.
    for _ in range(20):
        await asyncio.sleep(0)
    mock_api.get_device.return_value = {**MOCK_DEVICE_DETAIL, "switchState": 0}
    await coordinator.async_refresh()  # The report: off. A second try queues up.
    entity._command_lock.release()
    await newer
    await hass.async_block_till_done(wait_background_tasks=True)

    assert [step for step in pauses if step[0] != "poll"] == ["off"]
    assert hass.states.get(_entity_id()).state == STATE_OFF


async def test_second_try_is_queued_only_once(hass, mock_api, pauses, clock, caplog):
    """Another report of "off" while the second try waits its turn adds nothing."""
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_again_once", unique_id="test_client_id_again_once",
    )
    _note_commands(mock_api, pauses)
    await _turn_on(hass)
    clock.now += _CONFIRM_AFTER
    pauses.clear()

    entity = _entity(hass)
    await entity._command_lock.acquire()  # Something keeps the second try waiting.
    mock_api.get_device.return_value = {**MOCK_DEVICE_DETAIL, "switchState": 0}
    await coordinator.async_refresh()
    clock.now += UPDATE_INTERVAL
    await coordinator.async_refresh()
    entity._command_lock.release()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert pauses == [
        ("poll", SHADOW_SETTLE),
        ("poll", SHADOW_SETTLE),
        ("light", _REPORT_CLEARANCE - SHADOW_SETTLE),
        "on",
        ("view", 1),
    ]
    assert caplog.text.count("Sending the turn-on again") == 1


async def test_second_try_that_fails_is_logged(hass, mock_api, pauses, clock, caplog):
    """Nobody is waiting on the second try, so its failure goes to the log."""
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_again_fails", unique_id="test_client_id_again_fails",
    )
    await _turn_on(hass)
    mock_api.set_switch_state.side_effect = TrimlightApiError("502 Bad Gateway")

    clock.now += _CONFIRM_AFTER
    await _poll(hass, coordinator, mock_api, switch_state=0)

    assert "The second try at turning on" in caplog.text
    assert "502 Bad Gateway" in caplog.text
    # And no third: what the controller reports is shown.
    mock_api.set_switch_state.reset_mock()
    clock.now += UPDATE_INTERVAL
    await _poll(hass, coordinator, mock_api, switch_state=0)
    mock_api.set_switch_state.assert_not_awaited()
    assert hass.states.get(_entity_id()).state == STATE_OFF


async def test_second_try_is_dropped_when_the_integration_is_unloaded(
    hass, mock_api, pauses, clock
):
    """A second try still waiting its turn does not outlive the entity."""
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_again_unload", unique_id="test_client_id_again_unload",
    )
    _note_commands(mock_api, pauses)
    await _turn_on(hass)
    clock.now += _CONFIRM_AFTER
    pauses.clear()

    entity = _entity(hass)
    await entity._command_lock.acquire()
    mock_api.get_device.return_value = {**MOCK_DEVICE_DETAIL, "switchState": 0}
    await coordinator.async_refresh()
    assert await hass.config_entries.async_unload("test_entry_again_unload")
    entity._command_lock.release()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert [step for step in pauses if step[0] != "poll"] == []


async def test_turning_off_stops_a_second_try_still_waiting_its_turn(
    hass, mock_api, pauses, clock
):
    """Off means off: a second try that has not gone out yet is not sent first.

    Left to run, it lit the strip, and the turn-off then had to wait behind
    it for the controller to come on: lights on for seconds after they were
    switched off.
    """
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_off_stops", unique_id="test_client_id_off_stops",
    )
    _note_commands(mock_api, pauses)
    await _turn_on(hass)
    clock.now += _CONFIRM_AFTER
    pauses.clear()

    entity = _entity(hass)
    await entity._command_lock.acquire()  # Keeps the second try waiting.
    mock_api.get_device.return_value = {**MOCK_DEVICE_DETAIL, "switchState": 0}
    await coordinator.async_refresh()  # The report: off. A second try queues up.
    assert entity._retry_task is not None and not entity._retry_task.done()
    turning_off = asyncio.ensure_future(_turn_off(hass))  # Behind it in the queue.
    for _ in range(20):
        await asyncio.sleep(0)
    entity._command_lock.release()
    await turning_off
    await hass.async_block_till_done(wait_background_tasks=True)

    assert [step for step in pauses if step[0] != "poll"] == ["off"]
    assert hass.states.get(_entity_id()).state == STATE_OFF


async def test_poll_during_a_slow_command_does_not_undo_what_it_wrote(
    hass, mock_api, pauses, clock
):
    """A command that outlasts the cooldown is not shown as it was before it.

    With the cloud timing out and being tried again, a turn-on can take
    longer than the minute its optimistic state is held for. A poll then
    wrote "off" back into the entity, and the stamp taken when the command
    ended held that for a minute more, over a strip that was lit.
    """
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_slow", unique_id="test_client_id_slow",
    )
    answered = asyncio.Event()

    async def slow_view(device_id, effect_id):
        await answered.wait()

    mock_api.view_effect.side_effect = slow_view
    turning_on = asyncio.ensure_future(_turn_on(hass, **{ATTR_EFFECT: "NEW YEAR"}))
    for _ in range(20):
        await asyncio.sleep(0)
    assert hass.states.get(_entity_id()).state == STATE_ON

    # Longer than the cooldown, and than the poll is kept away for.
    clock.now += max(_COMMAND_COOLDOWN, _QUIET_LIMIT) + 5.0
    mock_api.get_devices.reset_mock()
    mock_api.get_device.return_value = {**MOCK_DEVICE_DETAIL, "switchState": 0}
    await coordinator.async_refresh()
    mock_api.get_devices.assert_awaited_once()  # A real poll, not a skipped one.
    assert hass.states.get(_entity_id()).state == STATE_ON

    answered.set()
    await turning_on
    state = hass.states.get(_entity_id())
    assert state.state == STATE_ON
    assert state.attributes.get(ATTR_EFFECT) == "NEW YEAR"


async def test_colour_from_off_does_not_depend_on_the_effect_it_wakes_with(
    hass, mock_api, pauses, clock
):
    """A colour is still set when the effect shown first is refused.

    That effect is Home Assistant's own choice, to bring the strip on with.
    Deleted in the Trimlight app since the last poll, the cloud refuses it,
    and the turn-on used to fail there although the colour does not need it.
    It carries on as it does when there is nothing to show first.
    """
    await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_wake_refused", unique_id="test_client_id_wake_refused",
    )
    _note_commands(mock_api, pauses)

    async def view_effect(device_id, effect_id):
        if effect_id == 1:
            raise TrimlightApiError(
                "API error 12005: The effect does not exist", code=12005
            )
        pauses.append(("view", effect_id))

    mock_api.view_effect.side_effect = view_effect
    await _turn_on(hass, **{ATTR_HS_COLOR: (0.0, 100.0)})

    assert pauses == [
        "on", ("save", -1, 255),
        ("light", _WAKE_SETTLE),
        ("view", 99),
    ]
    state = hass.states.get(_entity_id())
    assert state.state == STATE_ON
    assert state.attributes.get(ATTR_EFFECT) == HA_COLOR_EFFECT_NAME
    assert state.attributes.get(ATTR_HS_COLOR) == (0.0, 100.0)


async def test_colour_from_off_fails_when_the_cloud_does_not_answer(
    hass, mock_api, pauses, clock
):
    """No answer is not a refusal: there is no telling what the controller got."""
    await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_wake_lost", unique_id="test_client_id_wake_lost",
    )
    _note_commands(mock_api, pauses)
    mock_api.view_effect.side_effect = TrimlightApiError("Request timed out")

    with pytest.raises(HomeAssistantError):
        await _turn_on(hass, **{ATTR_HS_COLOR: (0.0, 100.0)})

    assert pauses == ["on"]
    mock_api.save_effect.assert_not_awaited()


async def test_second_try_that_cannot_be_sent_is_not_tried_again(
    hass, mock_api, pauses, clock, caplog
):
    """A second try refused before anything is sent is the only one there is.

    Its effect deleted in the Trimlight app meanwhile, say. The turn-on it
    was a second try at stayed on record, so the next report of "off" logged
    and queued the same refused try once more.
    """
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_again_gone", unique_id="test_client_id_again_gone",
    )
    _note_commands(mock_api, pauses)
    await _turn_on(hass, **{ATTR_EFFECT: "NEW YEAR"})
    pauses.clear()
    left = [e for e in MOCK_DEVICE_DETAIL["effects"] if e["name"] != "NEW YEAR"]

    clock.now += _CONFIRM_AFTER
    await _poll(hass, coordinator, mock_api, switch_state=0, effects=left)
    assert caplog.text.count("Sending the turn-on again") == 1
    assert "The second try at turning on" in caplog.text

    clock.now += UPDATE_INTERVAL - SHADOW_SETTLE  # Still within the cooldown.
    await _poll(hass, coordinator, mock_api, switch_state=0, effects=left)
    assert caplog.text.count("Sending the turn-on again") == 1
    assert [step for step in pauses if step[0] != "poll"] == []
    assert _entity(hass)._unconfirmed is None


async def test_call_cancelled_while_it_waits_leaves_the_wait_to_the_next(
    hass, mock_api, pauses, clock
):
    """The time a controller needs to come on is not forgotten with the call.

    An automation that is restarted cancels the call it was waiting on. That
    call had already taken the wait off the record, so the next command went
    out at once, to a controller that was still dropping what it was sent.
    """
    await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_cancelled", unique_id="test_client_id_cancelled",
    )
    _note_commands(mock_api, pauses)
    await _turn_on(hass)
    pauses.clear()
    clock.now += 2.0

    async def never_over(seconds):
        pauses.append(("light", seconds))
        await asyncio.Event().wait()

    with patch("custom_components.trimlight_edge.light._pause", never_over):
        waiting = asyncio.ensure_future(_turn_on(hass, **{ATTR_BRIGHTNESS: 100}))
        for _ in range(20):
            await asyncio.sleep(0)
        assert pauses == [("light", _WAKE_SETTLE - 2.0)]
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting

    pauses.clear()
    clock.now += 1.0
    await _turn_off(hass)
    assert pauses == [("light", _WAKE_SETTLE - 3.0), "off"]


async def test_effect_after_a_turn_off_sent_to_a_light_that_was_off_is_sent_twice(
    hass, mock_api, pauses, clock
):
    """A turn-off to a controller that is off must not cost the effect.

    A controller that is off does nothing with the first command it gets
    after a request to report. Home Assistant counts on that being its
    power-on. A turn-off sent to a light that is off already takes that place
    instead, so the power-on is acted on, the strip comes on with what it
    last showed, and the effect command falls where the controller takes
    nothing. The effect is therefore sent again once the controller has come
    on, the way it goes out with a brightness.
    """
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_off_twice", unique_id="test_client_id_off_twice",
    )
    await _poll(hass, coordinator, mock_api, switch_state=0)
    clock.now += _REPORT_CLEARANCE + 3.0
    pauses.clear()
    _note_commands(mock_api, pauses)

    await _turn_off(hass)
    clock.now += 1.0
    await _turn_on(hass, **{ATTR_EFFECT: "INDEPENDENCE DAY"})
    assert pauses == [
        "off",
        "on", ("view", 2),
        ("light", _WAKE_SETTLE),
        "on", ("view", 2),
    ]

    # Once that has gone out, things are as usual again.
    await _turn_off(hass)
    clock.now += UPDATE_INTERVAL
    await _poll(hass, coordinator, mock_api, switch_state=0)
    clock.now += _REPORT_CLEARANCE + 3.0
    pauses.clear()
    await _turn_on(hass, **{ATTR_EFFECT: "INDEPENDENCE DAY"})
    assert pauses == ["on", ("view", 2)]


async def test_request_to_report_after_such_a_turn_off_starts_things_over(
    hass, mock_api, pauses, clock
):
    """A poll since the turn-off, and the controller ignores the power-on again."""
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_off_polled", unique_id="test_client_id_off_polled",
    )
    await _poll(hass, coordinator, mock_api, switch_state=0)
    clock.now += _REPORT_CLEARANCE + 3.0
    _note_commands(mock_api, pauses)
    await _turn_off(hass)

    clock.now += UPDATE_INTERVAL
    await _poll(hass, coordinator, mock_api, switch_state=0)
    clock.now += _REPORT_CLEARANCE + 3.0
    pauses.clear()
    await _turn_on(hass, **{ATTR_EFFECT: "INDEPENDENCE DAY"})
    assert pauses == ["on", ("view", 2)]


async def test_turn_off_of_a_light_that_was_on_changes_nothing_about_the_next(
    hass, mock_api, pauses, clock
):
    """A controller switched off from on takes everything: nothing is repeated."""
    coordinator = await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_off_from_on", unique_id="test_client_id_off_from_on",
    )
    await _poll(hass, coordinator, mock_api, switch_state=1)
    clock.now += _REPORT_CLEARANCE + 3.0
    pauses.clear()
    _note_commands(mock_api, pauses)

    await _turn_off(hass)
    clock.now += 1.0
    await _turn_on(hass, **{ATTR_EFFECT: "INDEPENDENCE DAY"})
    assert pauses == ["off", "on", ("view", 2)]


# --------------------------------------------------------------------------- #
# The show_pattern action: a pattern played without saving it                 #
# --------------------------------------------------------------------------- #
#
# Measured on a real controller with scripts/trimlight_preview_probe.py
# (firmware 1.17.75). A controller that is on showed every pattern it was
# sent through the API's preview endpoint, at once: twelve of twelve. One
# that is off showed none. "Power on, the pattern" left the strip dark 3
# times of 3, with the pattern in the controller's report as its current
# effect. Brought on first the way a plain turn-on does it ("power on, show
# an effect, 7 s, power on, the pattern"), it showed the pattern 3 times of
# 3. tests/test_measured_controller.py plays the action against a controller
# that behaves this way; the tests here pin down each step.

# The two calls the feature request gave, and what goes to the controller.
_OWN_PATTERN = {
    "colors": ["#FF0000", "#FFFFFF"],
    "counts": [4, 4],
    "mode": 1,
    "speed": 60,
    "brightness": 200,
}
_OWN_PATTERN_SENT = {
    "category": 1,
    "mode": 1,
    "speed": 60,
    "brightness": 200,
    "pixels": [
        {"index": 0, "count": 4, "color": 0xFF0000, "disable": False},
        {"index": 1, "count": 4, "color": 0xFFFFFF, "disable": False},
    ],
}
_BUILT_IN = {
    "builtin": 42,
    "pixel_len": 10,
    "reverse": False,
    "speed": 100,
    "brightness": 200,
}
_BUILT_IN_SENT = {
    "category": 0,
    "mode": 42,
    "speed": 100,
    "brightness": 200,
    "pixelLen": 10,
    "reverse": False,
}


def _as_reported(pattern):
    """Return a pattern as a controller that shows it reports it.

    As it was sent, with no id, and the pixel list filled up to 30 entries.
    """
    if "pixels" not in pattern:
        return dict(pattern)
    pixels = [dict(entry) for entry in pattern["pixels"]]
    pixels += [
        {"index": i, "count": 0, "color": 0, "disable": False}
        for i in range(len(pixels), 30)
    ]
    return {**pattern, "pixels": pixels}


async def _show_pattern(hass, **fields):
    await hass.services.async_call(
        DOMAIN, SERVICE_SHOW_PATTERN, {"entity_id": _entity_id(), **fields},
        blocking=True,
    )


def test_pattern_waits_as_long_as_the_ones_measured_to_work():
    """The patterns that showed came 7 s after the strip was brought on."""
    assert _WAKE_SETTLE >= 7.0


async def test_pattern_on_a_lit_light_is_sent_at_once(hass, mock_api, pauses, clock):
    """A light that is on gets the power-on and the pattern, and nothing else.

    A controller that is on showed every pattern it was sent, whenever it
    was sent, so there is no waiting, even straight after a poll. Nothing is
    saved on the controller, and no saved effect is shown first.
    """
    coordinator = await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_pattern_lit", unique_id="test_client_id_pattern_lit",
    )
    await _poll(hass, coordinator, mock_api, switch_state=1)  # Moments ago.
    pauses.clear()
    _note_commands(mock_api, pauses)

    await _show_pattern(hass, **_OWN_PATTERN)

    assert pauses == ["on", ("pattern", _OWN_PATTERN_SENT)]
    mock_api.preview_effect.assert_awaited_once_with(
        MOCK_DEVICE_ID, _OWN_PATTERN_SENT
    )
    mock_api.save_effect.assert_not_called()
    mock_api.view_effect.assert_not_called()
    state = hass.states.get(_entity_id())
    assert state.state == STATE_ON
    assert state.attributes.get(ATTR_BRIGHTNESS) == 200


async def test_built_in_animation_is_played_by_its_number(hass, mock_api):
    """The animations a controller comes with, which no saved effect is."""
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_pattern_builtin",
        unique_id="test_client_id_pattern_builtin",
    )
    await _show_pattern(hass, **_BUILT_IN)

    mock_api.set_switch_state.assert_awaited_once_with(MOCK_DEVICE_ID, 1)
    mock_api.preview_effect.assert_awaited_once_with(MOCK_DEVICE_ID, _BUILT_IN_SENT)
    mock_api.save_effect.assert_not_called()
    assert hass.states.get(_entity_id()).attributes.get(ATTR_BRIGHTNESS) == 200


async def test_pattern_from_off_brings_the_strip_on_first(
    hass, mock_api, pauses, clock
):
    """A light that is off is lit with what it last showed, then sent the pattern.

    A controller that is off takes a pattern as its current effect and stays
    dark: 3 times of 3, with Home Assistant showing the light on. So the
    strip is brought on as a plain turn-on would bring it on, left the time
    it needs, and then sent the power-on and the pattern, which is the order
    that showed the pattern 3 times of 3.
    """
    await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_pattern_off", unique_id="test_client_id_pattern_off",
    )
    _note_commands(mock_api, pauses)

    await _show_pattern(hass, **_OWN_PATTERN)

    assert pauses == [
        "on", ("view", 1),
        ("light", _WAKE_SETTLE),
        "on", ("pattern", _OWN_PATTERN_SENT),
    ]
    mock_api.save_effect.assert_not_called()
    state = hass.states.get(_entity_id())
    assert state.state == STATE_ON
    assert state.attributes.get(ATTR_EFFECT) is None
    assert state.attributes.get(ATTR_BRIGHTNESS) == 200


async def test_pattern_from_off_with_nothing_to_bring_the_strip_on_with(
    hass, mock_api, pauses, clock
):
    """With no saved effect to show first, a second power-on stands in for it.

    It is then the command the controller acts on, and the strip comes on
    with what it last showed: "power on twice, 7 s, power on, the pattern"
    showed the pattern 2 times of 2.
    """
    await _setup_integration(
        hass, mock_api, coordinator_data=_off(effects=[], currentEffect=None),
        entry_id="test_entry_pattern_bare", unique_id="test_client_id_pattern_bare",
    )
    _note_commands(mock_api, pauses)

    await _show_pattern(hass, **_BUILT_IN)

    assert pauses == [
        "on", "on",
        ("light", _WAKE_SETTLE),
        "on", ("pattern", _BUILT_IN_SENT),
    ]
    assert hass.states.get(_entity_id()).state == STATE_ON


async def test_pattern_from_off_keeps_its_distance_from_the_poll(
    hass, mock_api, pauses, clock
):
    """Like every turn-on from off, it waits until the last poll is far behind."""
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_pattern_clear", unique_id="test_client_id_pattern_clear",
    )
    await _poll(hass, coordinator, mock_api, switch_state=0)
    clock.now += 0.5  # Two seconds after the request, with the poll's own wait.
    pauses.clear()
    _note_commands(mock_api, pauses)

    await _show_pattern(hass, **_OWN_PATTERN)

    assert pauses == [
        ("light", _REPORT_CLEARANCE - 2.0),
        "on", ("view", 1),
        ("light", _WAKE_SETTLE),
        "on", ("pattern", _OWN_PATTERN_SENT),
    ]


async def test_poll_stays_away_until_a_pattern_from_off_is_shown(
    hass, mock_api, clock
):
    """No poll falls between bringing the strip on and its pattern, or just after."""
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_pattern_held", unique_id="test_client_id_pattern_held",
    )
    polls_sent = []

    async def poll_comes_due(*args):
        await coordinator.async_refresh()
        polls_sent.append(mock_api.get_devices.await_count)

    mock_api.view_effect.side_effect = poll_comes_due
    mock_api.preview_effect.side_effect = poll_comes_due
    await _show_pattern(hass, **_OWN_PATTERN)
    assert polls_sent == [0, 0]
    assert coordinator.last_update_success

    clock.now += _QUIET_AFTER_TURN_ON - 0.1
    await coordinator.async_refresh()
    mock_api.get_devices.assert_not_awaited()

    clock.now += 0.2
    await coordinator.async_refresh()
    mock_api.get_devices.assert_awaited_once()


async def test_pattern_straight_after_a_turn_on_waits_for_the_controller(
    hass, mock_api, pauses, clock
):
    """A pattern that closely follows a turn-on from off is held back.

    A controller that has just been brought on takes no other command for a
    few seconds, and the patterns that showed came 7 s after it was. What
    follows a pattern from off goes out at once, though: the strip had come
    on before the pattern was sent.
    """
    await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_pattern_settle",
        unique_id="test_client_id_pattern_settle",
    )
    _note_commands(mock_api, pauses)

    await _turn_on(hass)
    clock.now += 2.0
    await _show_pattern(hass, **_OWN_PATTERN)
    assert pauses == [
        "on", ("view", 1),
        ("light", _WAKE_SETTLE - 2.0),
        "on", ("pattern", _OWN_PATTERN_SENT),
    ]

    await _turn_off(hass)
    pauses.clear()
    await _show_pattern(hass, **_BUILT_IN)
    await _turn_off(hass)
    assert pauses == [
        "on", ("view", 1),
        ("light", _WAKE_SETTLE),
        "on", ("pattern", _BUILT_IN_SENT),
        "off",
    ]


async def test_pattern_from_off_does_not_depend_on_the_effect_it_wakes_with(
    hass, mock_api, pauses, clock
):
    """A pattern is still shown when the effect shown first is refused.

    That effect is Home Assistant's own choice, to bring the strip on with.
    Deleted in the Trimlight app since the last poll, the cloud refuses it.
    The pattern does not need it, so the turn-on carries on as it does when
    there is nothing to show first.
    """
    await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_pattern_refused",
        unique_id="test_client_id_pattern_refused",
    )
    _note_commands(mock_api, pauses)
    mock_api.view_effect.side_effect = TrimlightApiError(
        "API error 12005: The effect does not exist", code=12005
    )

    await _show_pattern(hass, **_OWN_PATTERN)

    assert pauses == [
        "on", "on",
        ("light", _WAKE_SETTLE),
        "on", ("pattern", _OWN_PATTERN_SENT),
    ]
    assert hass.states.get(_entity_id()).state == STATE_ON


async def test_pattern_from_off_fails_when_the_cloud_does_not_answer(
    hass, mock_api, pauses, clock
):
    """No answer is not a refusal: there is no telling what the controller got."""
    await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_pattern_lost", unique_id="test_client_id_pattern_lost",
    )
    _note_commands(mock_api, pauses)
    mock_api.view_effect.side_effect = TrimlightApiError("Request timed out")

    with pytest.raises(HomeAssistantError, match="Failed to show the pattern on"):
        await _show_pattern(hass, **_OWN_PATTERN)

    assert pauses == ["on"]
    mock_api.preview_effect.assert_not_awaited()
    assert hass.states.get(_entity_id()).state == STATE_OFF


async def test_rejected_credentials_fail_a_pattern(hass, mock_api, pauses, clock):
    """Credentials rejected while the strip is brought on fail the call."""
    await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_pattern_auth", unique_id="test_client_id_pattern_auth",
    )
    mock_api.view_effect.side_effect = TrimlightAuthError(
        "API auth error 12001: Invalid API authentication", code=12001
    )

    with pytest.raises(HomeAssistantError, match="12001"):
        await _show_pattern(hass, **_OWN_PATTERN)

    mock_api.preview_effect.assert_not_awaited()


async def test_pattern_that_fails_leaves_the_light_as_it_was(hass, mock_api):
    """A pattern the cloud refuses fails the call and is not shown as showing."""
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_pattern_fails", unique_id="test_client_id_pattern_fails",
    )
    mock_api.preview_effect.side_effect = TrimlightApiError(
        "API error 12999: Internal API error", code=12999
    )

    with pytest.raises(
        HomeAssistantError,
        match=f"Failed to show the pattern on {_entity_id()}: API error 12999",
    ):
        await _show_pattern(hass, **_OWN_PATTERN)

    state = hass.states.get(_entity_id())
    assert state.state == STATE_ON
    assert state.attributes.get(ATTR_EFFECT) == "NEW YEAR"
    assert state.attributes.get(ATTR_BRIGHTNESS) == 255


async def test_pattern_that_fails_from_off_shows_what_the_next_poll_reports(
    hass, mock_api, pauses, clock
):
    """The strip was brought on by then, and Home Assistant must not hide it.

    The call fails and the light goes back to off, with nothing held over
    what the controller says next: it is on, showing the effect it was
    brought on with.
    """
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_pattern_half", unique_id="test_client_id_pattern_half",
    )
    mock_api.preview_effect.side_effect = TrimlightApiError("502 Bad Gateway")

    with pytest.raises(HomeAssistantError, match="Failed to show the pattern on"):
        await _show_pattern(hass, **_OWN_PATTERN)
    assert hass.states.get(_entity_id()).state == STATE_OFF

    clock.now += _QUIET_AFTER_TURN_ON + 0.1
    await _poll(hass, coordinator, mock_api, switch_state=1)
    state = hass.states.get(_entity_id())
    assert state.state == STATE_ON
    assert state.attributes.get(ATTR_EFFECT) == "NEW YEAR"
    assert state.attributes.get(ATTR_BRIGHTNESS) == 255


async def test_call_that_names_no_pattern_sends_nothing(hass, mock_api):
    """A call that cannot be a pattern fails before the light is touched."""
    await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_pattern_bad", unique_id="test_client_id_pattern_bad",
    )

    with pytest.raises(ServiceValidationError, match="Give either 'colors'"):
        await _show_pattern(hass, brightness=200)
    with pytest.raises(ServiceValidationError, match="not both"):
        await _show_pattern(hass, colors=["#FF0000"], builtin=42)
    with pytest.raises(ServiceValidationError, match="one count for each colour"):
        await _show_pattern(hass, colors=["#FF0000", "#FFFFFF"], counts=[4])
    with pytest.raises(vol.Invalid):
        await _show_pattern(hass, colors=[112233])
    with pytest.raises(vol.Invalid):
        await _show_pattern(hass, builtin=180)

    mock_api.set_switch_state.assert_not_called()
    mock_api.preview_effect.assert_not_called()
    assert hass.states.get(_entity_id()).state == STATE_OFF


async def test_pattern_is_not_a_light_turn_on_parameter(hass, mock_api):
    """Only the action carries a pattern: ``light.turn_on`` takes none."""
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_pattern_only", unique_id="test_client_id_pattern_only",
    )
    with pytest.raises(vol.Invalid):
        await _turn_on(hass, pattern=_OWN_PATTERN_SENT)
    mock_api.preview_effect.assert_not_called()


async def test_pattern_keeps_the_brightness_the_light_has(hass, mock_api):
    """Named no brightness, a pattern is shown at the one the light is at."""
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    data = {
        MOCK_DEVICE_ID: {
            **device,
            "currentEffect": {**device["currentEffect"], "brightness": 171},
        }
    }
    await _setup_integration(
        hass, mock_api, coordinator_data=data,
        entry_id="test_entry_pattern_dim", unique_id="test_client_id_pattern_dim",
    )
    assert hass.states.get(_entity_id()).attributes.get(ATTR_BRIGHTNESS) == 171

    await _show_pattern(hass, builtin=42)

    assert mock_api.preview_effect.await_args.args[1]["brightness"] == 171
    assert hass.states.get(_entity_id()).attributes.get(ATTR_BRIGHTNESS) == 171


async def test_light_names_no_effect_while_a_pattern_shows(
    hass, mock_api, pauses, clock
):
    """A pattern is none of the saved effects, and is not shown as one.

    Not when it is sent, and not once the controller's own reports are what
    Home Assistant shows: the controller reports the pattern as it runs it,
    which matches nothing it has saved.
    """
    coordinator = await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_pattern_named", unique_id="test_client_id_pattern_named",
    )
    assert hass.states.get(_entity_id()).attributes.get(ATTR_EFFECT) == "NEW YEAR"

    await _show_pattern(hass, **_OWN_PATTERN)
    assert hass.states.get(_entity_id()).attributes.get(ATTR_EFFECT) is None

    for current in (_as_reported(_OWN_PATTERN_SENT), _as_reported(_BUILT_IN_SENT)):
        clock.now += _COMMAND_COOLDOWN + 1.0
        await _poll(hass, coordinator, mock_api, switch_state=1, currentEffect=current)
        state = hass.states.get(_entity_id())
        assert state.state == STATE_ON
        assert state.attributes.get(ATTR_EFFECT) is None
        assert state.attributes.get(ATTR_BRIGHTNESS) == 200


async def test_pattern_of_one_colour_shows_as_the_colour_of_the_light(
    hass, mock_api, pauses, clock
):
    """The colour picker follows a pattern as it follows the Trimlight app.

    Once the controller reports the strip in a single colour, that is the
    colour of the light. Until then the light keeps the colour it had.
    """
    coordinator = await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_pattern_solid", unique_id="test_client_id_pattern_solid",
    )
    before = hass.states.get(_entity_id()).attributes.get(ATTR_HS_COLOR)

    await _show_pattern(hass, colors=["#00FF00"], brightness=200)
    sent = mock_api.preview_effect.await_args.args[1]
    assert hass.states.get(_entity_id()).attributes.get(ATTR_HS_COLOR) == before

    clock.now += _COMMAND_COOLDOWN + 1.0
    await _poll(
        hass, coordinator, mock_api, switch_state=1, currentEffect=_as_reported(sent)
    )
    state = hass.states.get(_entity_id())
    assert state.attributes.get(ATTR_HS_COLOR) == (120.0, 100.0)
    assert state.attributes.get(ATTR_EFFECT) is None


async def test_pattern_that_is_a_saved_effect_is_named_once_it_is_reported(
    hass, mock_api, pauses, clock
):
    """A pattern with the content of a saved effect is that effect.

    The controller reports what it runs, and Home Assistant names it by its
    content, as it does for an effect started from the Trimlight app. A
    brightness then has an effect to be saved into again.
    """
    coordinator = await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_pattern_same", unique_id="test_client_id_pattern_same",
    )
    await _turn_on(hass, **{ATTR_EFFECT: "INDEPENDENCE DAY"})
    await _show_pattern(hass, colors=["#DD6414"])  # NEW YEAR, as it is saved.
    sent = mock_api.preview_effect.await_args.args[1]
    assert hass.states.get(_entity_id()).attributes.get(ATTR_EFFECT) is None

    clock.now += _COMMAND_COOLDOWN + 1.0
    await _poll(
        hass, coordinator, mock_api, switch_state=1, currentEffect=_as_reported(sent)
    )
    assert hass.states.get(_entity_id()).attributes.get(ATTR_EFFECT) == "NEW YEAR"

    _note_commands(mock_api, pauses)
    pauses.clear()
    await _turn_on(hass, **{ATTR_BRIGHTNESS: 100})
    assert pauses == ["on", ("save", 1, 100), ("view", 1)]


async def test_brightness_alone_is_refused_while_a_pattern_shows(
    hass, mock_api, pauses, clock
):
    """A brightness is saved into an effect, and a pattern is not saved.

    So there is nothing to apply it to, and the slider says so. It never
    re-saves the effect the pattern took the place of, which would put that
    effect back on the strip. The action itself is how a pattern's
    brightness is changed.
    """
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_pattern_slider",
        unique_id="test_client_id_pattern_slider",
    )
    await _show_pattern(hass, **_OWN_PATTERN)
    _note_commands(mock_api, pauses)

    with pytest.raises(ServiceValidationError, match="cannot tell which effect"):
        await _turn_on(hass, **{ATTR_BRIGHTNESS: 100})
    assert pauses == []
    assert hass.states.get(_entity_id()).attributes.get(ATTR_BRIGHTNESS) == 200

    await _show_pattern(hass, **{**_OWN_PATTERN, "brightness": 100})
    assert pauses == ["on", ("pattern", {**_OWN_PATTERN_SENT, "brightness": 100})]
    assert hass.states.get(_entity_id()).attributes.get(ATTR_BRIGHTNESS) == 100


async def test_plain_turn_on_leaves_a_pattern_that_is_showing_alone(
    hass, mock_api, pauses, clock
):
    """A scene or a double tap must not put a saved effect over the pattern."""
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_pattern_kept", unique_id="test_client_id_pattern_kept",
    )
    await _show_pattern(hass, **_OWN_PATTERN)
    _note_commands(mock_api, pauses)

    await _turn_on(hass)

    assert pauses == ["on"]
    assert hass.states.get(_entity_id()).attributes.get(ATTR_EFFECT) is None


async def test_effect_the_pattern_replaced_comes_back_at_the_next_turn_on(
    hass, mock_api, pauses, clock
):
    """Off and on again brings back the last saved effect, not the pattern.

    A pattern is not saved anywhere, so it is not what a turn-on brings
    back: that is the effect the light was showing before, as after any
    turn-off. Another pattern in between changes nothing about that.
    """
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_pattern_back", unique_id="test_client_id_pattern_back",
    )
    await _turn_on(hass, **{ATTR_EFFECT: "INDEPENDENCE DAY"})
    await _show_pattern(hass, **_OWN_PATTERN)
    await _show_pattern(hass, **_BUILT_IN)
    await _turn_off(hass)
    _note_commands(mock_api, pauses)

    await _turn_on(hass)

    assert pauses == ["on", ("view", 2)]
    state = hass.states.get(_entity_id())
    assert state.state == STATE_ON
    assert state.attributes.get(ATTR_EFFECT) == "INDEPENDENCE DAY"


async def test_effect_the_pattern_replaced_is_kept_across_a_restart(hass, mock_api):
    """What is saved for a restart names the effect to bring back, not nothing."""
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_pattern_restart",
        unique_id="test_client_id_pattern_restart",
    )
    await _show_pattern(hass, **_OWN_PATTERN)

    saved = _entity(hass).extra_restore_state_data.as_dict()
    assert saved["effect"] == "NEW YEAR"
    assert saved["brightness"] == 200


async def test_effect_or_colour_picked_over_a_pattern_works_as_ever(
    hass, mock_api, pauses, clock
):
    """A pattern leaves nothing behind that the next command has to mind."""
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_pattern_over", unique_id="test_client_id_pattern_over",
    )
    await _show_pattern(hass, **_OWN_PATTERN)
    _note_commands(mock_api, pauses)

    await _turn_on(hass, **{ATTR_EFFECT: "INDEPENDENCE DAY", ATTR_BRIGHTNESS: 120})
    assert pauses == ["on", ("save", 2, 120), ("view", 2)]
    state = hass.states.get(_entity_id())
    assert state.attributes.get(ATTR_EFFECT) == "INDEPENDENCE DAY"
    assert state.attributes.get(ATTR_BRIGHTNESS) == 120

    await _show_pattern(hass, **_BUILT_IN)
    pauses.clear()
    await _turn_on(hass, **{ATTR_HS_COLOR: (0.0, 100.0)})
    assert pauses == ["on", ("save", -1, 200), ("view", 99)]
    state = hass.states.get(_entity_id())
    assert state.attributes.get(ATTR_EFFECT) == HA_COLOR_EFFECT_NAME
    assert state.attributes.get(ATTR_BRIGHTNESS) == 200


async def test_pattern_the_controller_did_not_take_is_sent_once_more(
    hass, mock_api, pauses, clock, caplog
):
    """A report of "off" after a pattern sends it again, as a turn-on from off.

    Home Assistant took the light for on and sent the pattern at once, but
    the controller was off: switched off in the Trimlight app since the last
    poll, say. A controller that is off does not show a pattern, and the
    cloud answers success all the same. The report shows it, and the second
    try brings the strip on first.
    """
    coordinator = await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_pattern_again", unique_id="test_client_id_pattern_again",
    )
    _note_commands(mock_api, pauses)
    await _show_pattern(hass, **_OWN_PATTERN)
    assert pauses == ["on", ("pattern", _OWN_PATTERN_SENT)]
    pauses.clear()

    clock.now += _CONFIRM_AFTER
    await _poll(hass, coordinator, mock_api, switch_state=0)

    assert pauses == [
        ("poll", SHADOW_SETTLE),
        # Clear of the poll that brought the report.
        ("light", _REPORT_CLEARANCE - SHADOW_SETTLE),
        "on", ("view", 1),
        ("light", _WAKE_SETTLE),
        "on", ("pattern", _OWN_PATTERN_SENT),
    ]
    assert "Sending the turn-on again" in caplog.text
    state = hass.states.get(_entity_id())
    assert state.state == STATE_ON
    assert state.attributes.get(ATTR_EFFECT) is None
    assert state.attributes.get(ATTR_BRIGHTNESS) == 200

    # One more try, not a loop.
    pauses.clear()
    clock.now += _CONFIRM_AFTER
    await _poll(hass, coordinator, mock_api, switch_state=0)
    assert pauses == [("poll", SHADOW_SETTLE)]
    assert hass.states.get(_entity_id()).state == STATE_OFF


async def test_pattern_the_controller_took_is_left_at_that(
    hass, mock_api, pauses, clock
):
    """A report of "on" settles a pattern, and nothing more is sent."""
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_pattern_took", unique_id="test_client_id_pattern_took",
    )
    _note_commands(mock_api, pauses)
    await _show_pattern(hass, **_OWN_PATTERN)
    pauses.clear()

    clock.now += _CONFIRM_AFTER
    await _poll(
        hass, coordinator, mock_api, switch_state=1,
        currentEffect=_as_reported(_OWN_PATTERN_SENT),
    )

    assert pauses == [("poll", SHADOW_SETTLE)]
    assert _entity(hass)._unconfirmed is None
    assert hass.states.get(_entity_id()).state == STATE_ON


async def test_pattern_while_the_timer_has_the_light_lit(hass, mock_api, pauses, clock):
    """A light its timer has lit is sent its pattern as one that is off is.

    The power-on takes the controller off its timer, and a pattern sent
    straight after that was not among the sequences tried. So the strip is
    told again what it is showing and left to settle, which is the order a
    controller was measured to take a pattern in.
    """
    data = _timer_device([_daily_entry((18, 0), (23, 0))])
    with patch(
        "custom_components.trimlight_edge.light.dt_util.now", return_value=_MONDAY
    ):
        await _setup_integration(
            hass, mock_api, coordinator_data=data,
            entry_id="test_entry_pattern_timer_lit",
            unique_id="test_client_id_pattern_timer_lit",
        )
        assert hass.states.get(_entity_id()).state == STATE_ON
        _note_commands(mock_api, pauses)

        await _show_pattern(hass, **_OWN_PATTERN)

    assert pauses == [
        "on", ("view", 1),
        ("light", _WAKE_SETTLE),
        "on", ("pattern", _OWN_PATTERN_SENT),
    ]
    assert hass.states.get(_entity_id()).state == STATE_ON


async def test_pattern_for_a_timer_lit_light_keeps_its_distance_from_the_poll(
    hass, mock_api, pauses, clock
):
    """Sent as to a light that is off, it waits for the last poll to be far behind."""
    daily = [_daily_entry((18, 0), (23, 0))]
    with patch(
        "custom_components.trimlight_edge.light.dt_util.now", return_value=_MONDAY
    ):
        coordinator = await _setup_integration(
            hass, mock_api, coordinator_data=_timer_device(daily),
            entry_id="test_entry_pattern_timer_clear",
            unique_id="test_client_id_pattern_timer_clear",
        )
        await _poll(hass, coordinator, mock_api, switch_state=2, daily=daily)
        assert hass.states.get(_entity_id()).state == STATE_ON
        clock.now += 0.5  # Two seconds after the request, with the poll's own wait.
        pauses.clear()
        _note_commands(mock_api, pauses)

        await _show_pattern(hass, **_OWN_PATTERN)

    assert pauses == [
        ("light", _REPORT_CLEARANCE - 2.0),
        "on", ("view", 1),
        ("light", _WAKE_SETTLE),
        "on", ("pattern", _OWN_PATTERN_SENT),
    ]


async def test_poll_stays_away_until_a_pattern_for_a_timer_lit_light_is_shown(
    hass, mock_api, clock
):
    """No poll falls between taking the controller off its timer and the pattern."""
    with patch(
        "custom_components.trimlight_edge.light.dt_util.now", return_value=_MONDAY
    ):
        coordinator = await _setup_integration(
            hass, mock_api,
            coordinator_data=_timer_device([_daily_entry((18, 0), (23, 0))]),
            entry_id="test_entry_pattern_timer_held",
            unique_id="test_client_id_pattern_timer_held",
        )
        polls_sent = []

        async def poll_comes_due(*args):
            await coordinator.async_refresh()
            polls_sent.append(mock_api.get_devices.await_count)

        mock_api.view_effect.side_effect = poll_comes_due
        mock_api.preview_effect.side_effect = poll_comes_due
        await _show_pattern(hass, **_OWN_PATTERN)

    assert polls_sent == [0, 0]
    assert coordinator.last_update_success


async def test_second_pattern_for_a_light_taken_off_its_timer_is_sent_at_once(
    hass, mock_api, pauses, clock
):
    """Once a pattern has taken the controller off its timer, the next is not held.

    The controller is in manual mode and lit by then, which is how it was
    measured to show every pattern it was sent.
    """
    with patch(
        "custom_components.trimlight_edge.light.dt_util.now", return_value=_MONDAY
    ):
        await _setup_integration(
            hass, mock_api,
            coordinator_data=_timer_device([_daily_entry((18, 0), (23, 0))]),
            entry_id="test_entry_pattern_timer_twice",
            unique_id="test_client_id_pattern_timer_twice",
        )
        await _show_pattern(hass, **_OWN_PATTERN)
        pauses.clear()
        _note_commands(mock_api, pauses)

        await _show_pattern(hass, **_BUILT_IN)

    assert pauses == ["on", ("pattern", _BUILT_IN_SENT)]


async def test_pattern_that_fails_on_a_timer_lit_light_leaves_it_shown_as_it_was(
    hass, mock_api, pauses, clock
):
    """The call fails, and the light still shows as its timer has it.

    The controller is off its timer by then, so the turn-on that follows
    is sent as one from off: the strip is told again what to show.
    """
    with patch(
        "custom_components.trimlight_edge.light.dt_util.now", return_value=_MONDAY
    ):
        await _setup_integration(
            hass, mock_api,
            coordinator_data=_timer_device([_daily_entry((18, 0), (23, 0))]),
            entry_id="test_entry_pattern_timer_fails",
            unique_id="test_client_id_pattern_timer_fails",
        )
        mock_api.preview_effect.side_effect = TrimlightApiError("502 Bad Gateway")

        with pytest.raises(HomeAssistantError, match="Failed to show the pattern on"):
            await _show_pattern(hass, **{**_OWN_PATTERN, "brightness": 40})

        state = hass.states.get(_entity_id())
        assert state.state == STATE_ON
        assert state.attributes.get(ATTR_EFFECT) == "NEW YEAR"
        assert state.attributes.get(ATTR_BRIGHTNESS) == 255

        pauses.clear()
        _note_commands(mock_api, pauses)
        await hass.services.async_call(
            "light", "turn_on", {"entity_id": _entity_id()}, blocking=True
        )

    assert pauses == ["on", ("view", 1)]


async def test_pattern_while_the_timer_has_the_light_dark(hass, mock_api, pauses, clock):
    """A light its timer has dark is brought on like one that is off.

    Measured: a controller on its timer, with the lights off by its
    schedule, took a pattern as its current effect and stayed dark, still
    on its timer. It lit when it was powered on and shown an effect.
    """
    data = _timer_device([_daily_entry((18, 0), (23, 0))])
    with patch(
        "custom_components.trimlight_edge.light.dt_util.now",
        return_value=_MONDAY.replace(hour=10),
    ):
        await _setup_integration(
            hass, mock_api, coordinator_data=data,
            entry_id="test_entry_pattern_timer_dark",
            unique_id="test_client_id_pattern_timer_dark",
        )
        assert hass.states.get(_entity_id()).state == STATE_OFF
        _note_commands(mock_api, pauses)

        await _show_pattern(hass, **_OWN_PATTERN)

    assert pauses == [
        "on", ("view", 1),
        ("light", _WAKE_SETTLE),
        "on", ("pattern", _OWN_PATTERN_SENT),
    ]
    assert hass.states.get(_entity_id()).state == STATE_ON


async def test_show_pattern_reaches_the_lights_of_every_account(hass, mock_api):
    """The action is registered once, and finds each account's lights."""
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_pattern_first", unique_id="test_client_id_pattern_first",
    )
    other_id = "device_xyz789"
    other = {
        other_id: {
            **MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID],
            "deviceId": other_id,
            "name": "Back Yard",
        }
    }
    await _setup_integration(
        hass, mock_api, coordinator_data=other,
        entry_id="test_entry_pattern_second",
        unique_id="test_client_id_pattern_second",
    )
    assert hass.services.has_service(DOMAIN, SERVICE_SHOW_PATTERN)

    await hass.services.async_call(
        DOMAIN, SERVICE_SHOW_PATTERN,
        {"entity_id": "light.back_yard", **_BUILT_IN},
        blocking=True,
    )
    mock_api.preview_effect.assert_awaited_once_with(other_id, _BUILT_IN_SENT)

    mock_api.preview_effect.reset_mock()
    await hass.services.async_call(
        DOMAIN, SERVICE_SHOW_PATTERN,
        {"entity_id": [_entity_id(), "light.back_yard"], **_OWN_PATTERN},
        blocking=True,
    )
    assert sorted(call.args[0] for call in mock_api.preview_effect.await_args_list) == [
        MOCK_DEVICE_ID, other_id,
    ]


# --------------------------------------------------------------------------- #
# The pattern designer's actions: save_pattern, get_patterns, delete_pattern  #
# --------------------------------------------------------------------------- #
#
# None of this was measured as such. A pattern is saved the way that follows
# from what was (see the notes on ``_ATTR_SAVE`` in light.py): a controller
# that is on did everything it was sent, saves included, and one that is off
# stores a save without lighting up, or loses it. So a save goes only to a
# strip that has been brought on, the way a pattern does, with the command
# that shows the saved effect behind it. An effect is deleted the way the
# lab deleted its own (the notes on ``_DELETE_CLEARANCE``): on a controller
# that is on, clear of other commands, and then looked for in the
# controller's own list. tests/test_measured_controller.py plays the actions
# against a controller that behaves as the measured one did; the tests here
# pin down each step.

_GAME_DAY = {"name": "Game Day", **_OWN_PATTERN}


def _stored(effect_id, name, sent):
    """Return a pattern as it is saved: under an id and a name, all 30 entries."""
    return {"id": effect_id, "name": name, **_as_reported(sent)}


async def _save_pattern(hass, **fields):
    await hass.services.async_call(
        DOMAIN, SERVICE_SAVE_PATTERN, {"entity_id": _entity_id(), **fields},
        blocking=True,
    )


async def _delete_pattern(hass, name):
    await hass.services.async_call(
        DOMAIN, SERVICE_DELETE_PATTERN, {"entity_id": _entity_id(), "name": name},
        blocking=True,
    )


async def _get_patterns(hass):
    response = await hass.services.async_call(
        DOMAIN, SERVICE_GET_PATTERNS, {"entity_id": _entity_id()},
        blocking=True, return_response=True,
    )
    return response[_entity_id()]


def _controller_takes_deletes(
    mock_api, timeline=None, *, acts=True, slow=0, answer=None
):
    """Have the mocked controller carry out the deletes it is sent, or not.

    A delete it acts on is gone from the effects it reports from then on, or
    only after ``slow`` more reports: the effect list lags a delete. Without
    ``acts`` it keeps the effect, and the cloud answers success all the same,
    unless ``answer`` is an error to answer with. Each delete is noted in
    ``timeline``, given one. What the controller reports otherwise is
    ``mock_api.get_device.return_value``, as ever.
    """
    reports_left: dict[int, int] = {}

    async def delete_effect(device_id, effect_id):
        if timeline is not None:
            timeline.append(("delete", effect_id))
        if acts:
            reports_left[effect_id] = slow
        if answer is not None:
            raise answer

    async def get_device(device_id):
        detail = mock_api.get_device.return_value
        gone = {effect_id for effect_id, left in reports_left.items() if left == 0}
        for effect_id, left in reports_left.items():
            reports_left[effect_id] = max(0, left - 1)
        return {
            **detail,
            "effects": [e for e in detail["effects"] if e.get("id") not in gone],
        }

    mock_api.delete_effect.side_effect = delete_effect
    mock_api.get_device.side_effect = get_device


# What a delete is followed by: a wait, and a poll to read the list.
_LOOK = [("light", _DELETE_CLEARANCE), ("poll", SHADOW_SETTLE)]
# The report read before snow and lightning are sent: a poll, at once.
_READ_FIRST = [("poll", SHADOW_SETTLE)]


def _effect_list(hass):
    return hass.states.get(_entity_id()).attributes["effect_list"]


async def test_save_pattern_on_a_lit_light_saves_it_and_shows_it(
    hass, mock_api, pauses, clock
):
    """A light that is on gets the power-on, the save, and the effect it made.

    A controller that is on did everything it was sent, so there is no
    waiting, even straight after a poll. The save does not repaint the strip,
    so the command that shows the saved effect follows it, as it follows the
    save of a colour. From there on the pattern is an effect like any other:
    the one the light shows, and in its effect list without waiting for a
    poll.
    """
    coordinator = await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_save_lit", unique_id="test_client_id_save_lit",
    )
    await _poll(hass, coordinator, mock_api, switch_state=1)  # Moments ago.
    pauses.clear()
    _note_commands(mock_api, pauses)

    await _save_pattern(hass, **_GAME_DAY)

    assert pauses == ["on", ("save", -1, 200), ("view", 99)]
    mock_api.save_effect.assert_awaited_once_with(
        MOCK_DEVICE_ID, _stored(-1, "Game Day", _OWN_PATTERN_SENT)
    )
    mock_api.preview_effect.assert_not_called()
    state = hass.states.get(_entity_id())
    assert state.state == STATE_ON
    assert state.attributes.get(ATTR_EFFECT) == "Game Day"
    assert state.attributes.get(ATTR_BRIGHTNESS) == 200
    assert _effect_list(hass) == ["NEW YEAR", "INDEPENDENCE DAY", "Game Day"]


async def test_pattern_is_saved_with_all_thirty_entries(hass, mock_api):
    """A saved pattern goes out in the shape a controller reports effects in.

    Thirty entries, the unused ones empty: what every effect this integration
    has saved went out as. A short list was only measured on the preview
    endpoint.
    """
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_save_shape", unique_id="test_client_id_save_shape",
    )
    await _save_pattern(hass, **_GAME_DAY)

    payload = mock_api.save_effect.await_args.args[1]
    assert [entry["index"] for entry in payload["pixels"]] == list(range(30))
    assert payload["pixels"][:2] == _OWN_PATTERN_SENT["pixels"]
    assert all(
        entry == {"index": entry["index"], "count": 0, "color": 0, "disable": False}
        for entry in payload["pixels"][2:]
    )
    assert {key: payload[key] for key in ("category", "mode", "speed")} == {
        "category": 1, "mode": 1, "speed": 60,
    }


async def test_built_in_animation_is_saved_with_its_pixel_length(hass, mock_api):
    """A built-in animation is saved by its number, as the cloud wants one.

    With ``pixelLen`` and ``reverse`` and no pixels: the cloud refuses a
    built-in effect saved without its pixel length.
    """
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_save_builtin", unique_id="test_client_id_save_builtin",
    )
    await _save_pattern(hass, name="Aurora", **_BUILT_IN)

    mock_api.save_effect.assert_awaited_once_with(
        MOCK_DEVICE_ID, {"id": -1, "name": "Aurora", **_BUILT_IN_SENT}
    )
    mock_api.view_effect.assert_awaited_once_with(MOCK_DEVICE_ID, 99)
    assert hass.states.get(_entity_id()).attributes.get(ATTR_EFFECT) == "Aurora"


async def test_pattern_saved_again_changes_the_one_effect(hass, mock_api, pauses):
    """Saving under a name HA has just saved under updates that effect.

    The polled effect list lags a save, so it does not have the pattern yet.
    Looked up there alone, the second save would make a second effect with
    the same name, which is one of the things that stops Trimlight's cloud
    reading a controller at all.
    """
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_save_twice", unique_id="test_client_id_save_twice",
    )
    _note_commands(mock_api, pauses)

    await _save_pattern(hass, **_GAME_DAY)
    await _save_pattern(hass, **{**_GAME_DAY, "brightness": 90})

    assert pauses == [
        "on", ("save", -1, 200), ("view", 99),
        "on", ("save", 99, 90), ("view", 99),
    ]
    assert _effect_list(hass).count("Game Day") == 1
    assert hass.states.get(_entity_id()).attributes.get(ATTR_BRIGHTNESS) == 90


@pytest.mark.parametrize("name", ["NEW YEAR", "New Year", "  new   year "])
async def test_pattern_takes_the_place_of_the_effect_that_has_its_name(
    hass, mock_api, name
):
    """A pattern is saved over the effect with its name, however it is cased.

    The Trimlight app lists names in capitals, where "New Year" next to "NEW
    YEAR" would look like one effect saved twice. So the name finds the
    effect whatever its case and spacing, and the effect then has the name
    as it was given.
    """
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_save_over", unique_id="test_client_id_save_over",
    )
    _note_commands(mock_api, [])  # A save over an effect answers with its id.
    await _save_pattern(hass, **{**_OWN_PATTERN, "name": name})

    tidy = " ".join(name.split())
    mock_api.save_effect.assert_awaited_once_with(
        MOCK_DEVICE_ID, _stored(1, tidy, _OWN_PATTERN_SENT)
    )
    mock_api.view_effect.assert_awaited_once_with(MOCK_DEVICE_ID, 1)
    assert _effect_list(hass) == [tidy, "INDEPENDENCE DAY"]
    assert hass.states.get(_entity_id()).attributes.get(ATTR_EFFECT) == tidy


async def test_save_pattern_from_off_brings_the_strip_on_first(
    hass, mock_api, pauses, clock
):
    """A light that is off is lit with what it last showed, then sent the save.

    A controller that is off and has been polled does nothing with the first
    command it is sent and acts on the next alone. "Power on, save, show"
    had the save take that one place 13 times of 13, with the strip dark. So
    the strip is brought on as for a pattern, and the save and the command
    that shows it go to a controller that is on.
    """
    await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_save_off", unique_id="test_client_id_save_off",
    )
    _note_commands(mock_api, pauses)

    await _save_pattern(hass, **_GAME_DAY)

    assert pauses == [
        "on", ("view", 1),
        ("light", _WAKE_SETTLE),
        "on", ("save", -1, 200), ("view", 99),
    ]
    state = hass.states.get(_entity_id())
    assert state.state == STATE_ON
    assert state.attributes.get(ATTR_EFFECT) == "Game Day"


async def test_save_pattern_from_off_with_nothing_to_bring_the_strip_on_with(
    hass, mock_api, pauses, clock
):
    """With no saved effect to show first, a second power-on stands in for it.

    The save still goes to a controller that has come on. Sent straight
    after the one power-on, as a colour's save is, it would be the command a
    controller that is off acts on, or the one it drops.
    """
    await _setup_integration(
        hass, mock_api, coordinator_data=_off(effects=[], currentEffect=None),
        entry_id="test_entry_save_bare", unique_id="test_client_id_save_bare",
    )
    _note_commands(mock_api, pauses)

    await _save_pattern(hass, **_GAME_DAY)

    assert pauses == [
        "on", "on",
        ("light", _WAKE_SETTLE),
        "on", ("save", -1, 200), ("view", 99),
    ]
    assert _effect_list(hass) == ["Game Day"]


async def test_save_pattern_from_off_keeps_its_distance_from_the_poll(
    hass, mock_api, pauses, clock
):
    """Like every turn-on from off, it waits until the last poll is far behind."""
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_save_clear", unique_id="test_client_id_save_clear",
    )
    await _poll(hass, coordinator, mock_api, switch_state=0)
    clock.now += 0.5  # Two seconds after the request, with the poll's own wait.
    pauses.clear()
    _note_commands(mock_api, pauses)

    await _save_pattern(hass, **_GAME_DAY)

    assert pauses == [
        ("light", _REPORT_CLEARANCE - 2.0),
        "on", ("view", 1),
        ("light", _WAKE_SETTLE),
        "on", ("save", -1, 200), ("view", 99),
    ]


async def test_save_pattern_on_a_light_its_timer_has_lit_goes_as_from_off(
    hass, mock_api, pauses, clock
):
    """A light its timer has lit is brought on before the save, like one that is off.

    That the timer has the strip lit is worked out from the schedule, and a
    controller that is dark after all would not store the pattern, with the
    cloud answering success and an id for it all the same.
    """
    data = _timer_device([_daily_entry((18, 0), (23, 0))])
    with patch(
        "custom_components.trimlight_edge.light.dt_util.now", return_value=_MONDAY
    ):
        await _setup_integration(
            hass, mock_api, coordinator_data=data,
            entry_id="test_entry_save_timer", unique_id="test_client_id_save_timer",
        )
        assert hass.states.get(_entity_id()).state == STATE_ON
        _note_commands(mock_api, pauses)

        await _save_pattern(hass, **_GAME_DAY)

    assert pauses == [
        "on", ("view", 1),
        ("light", _WAKE_SETTLE),
        "on", ("save", -1, 200), ("view", 99),
    ]


async def test_brightness_after_a_save_goes_into_the_saved_pattern(
    hass, mock_api, pauses
):
    """The brightness slider works on a pattern as soon as it is saved.

    A brightness is saved into the effect the light shows. That is now the
    pattern, which the polled list does not have yet, so it is saved again
    from Home Assistant's own record of it, as it was saved and by its id.
    """
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_save_dim", unique_id="test_client_id_save_dim",
    )
    await _save_pattern(hass, **_GAME_DAY)
    mock_api.save_effect.reset_mock()
    _note_commands(mock_api, pauses)
    pauses.clear()

    await _turn_on(hass, **{ATTR_BRIGHTNESS: 120})

    assert pauses == ["on", ("save", 99, 120), ("view", 99)]
    payload = mock_api.save_effect.await_args.args[1]
    assert payload == {
        **_stored(99, "Game Day", _OWN_PATTERN_SENT), "brightness": 120,
    }
    assert (await _get_patterns(hass))["patterns"][-1]["brightness"] == 120


async def test_pattern_cannot_be_saved_as_the_colour_pickers_effect(hass, mock_api):
    """The colour picker's own effect is found by its name and overwritten."""
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_save_slot", unique_id="test_client_id_save_slot",
    )
    for name in (HA_COLOR_EFFECT_NAME, "ha color"):
        with pytest.raises(ServiceValidationError, match="colour picker"):
            await _save_pattern(hass, **{**_OWN_PATTERN, "name": name})

    assert mock_api.mock_calls == []


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"effects": None}, "has not been able to read the effects"),
        ({"_detail_stale": True}, "may be out of date"),
        ({"_effects_carried": True}, "may be out of date"),
    ],
)
async def test_pattern_is_not_saved_on_a_list_that_cannot_be_relied_on(
    hass, mock_api, changes, message
):
    """No pattern is saved when Home Assistant cannot tell what is saved already.

    A pattern is saved over the effect that has its name, or as a new one
    when none has. On a list that never loaded, or that may have changed
    since it was read, a new one could be the second effect of that name.
    Nothing is sent, the power-on included, and the light is left as it was.
    """
    device = {**MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID], "switchState": 0, **changes}
    if device["effects"] is None:
        del device["effects"]
    await _setup_integration(
        hass, mock_api, coordinator_data={MOCK_DEVICE_ID: device},
        entry_id="test_entry_save_blind", unique_id="test_client_id_save_blind",
    )
    with pytest.raises(ServiceValidationError, match=message):
        await _save_pattern(hass, **_GAME_DAY)

    assert mock_api.mock_calls == []
    assert hass.states.get(_entity_id()).state == STATE_OFF


async def test_pattern_is_not_saved_on_a_controller_that_is_full(hass, mock_api):
    """A new effect is not sent to a controller that holds all it takes.

    One that takes the place of an effect is: that fills no slot.
    """
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    effects = [
        *device["effects"],
        *[
            {**device["effects"][0], "id": 100 + number, "name": f"FILLER {number}"}
            for number in range(PATTERN_MAX_SAVED - 2)
        ],
    ]
    await _setup_integration(
        hass, mock_api, coordinator_data={MOCK_DEVICE_ID: {**device, "effects": effects}},
        entry_id="test_entry_save_full", unique_id="test_client_id_save_full",
    )
    with pytest.raises(ServiceValidationError, match="already holds 60 effects"):
        await _save_pattern(hass, **_GAME_DAY)
    assert mock_api.mock_calls == []

    await _save_pattern(hass, **{**_OWN_PATTERN, "name": "FILLER 7"})
    assert mock_api.save_effect.await_args.args[1]["id"] == 107


async def test_pattern_does_not_replace_an_effect_of_the_other_kind(hass, mock_api):
    """A pattern of colours is not saved over a built-in animation, or back.

    Turning an effect of one kind into the other is nothing this integration
    has ever sent a controller.
    """
    await _setup_integration(
        hass, mock_api, coordinator_data=_with_builtin_effect(),
        entry_id="test_entry_save_kind", unique_id="test_client_id_save_kind",
    )
    with pytest.raises(ServiceValidationError, match="different kind of effect"):
        await _save_pattern(hass, **{**_OWN_PATTERN, "name": _BUILTIN_EFFECT["name"]})
    with pytest.raises(ServiceValidationError, match="different kind of effect"):
        await _save_pattern(hass, name="NEW YEAR", **_BUILT_IN)
    assert mock_api.mock_calls == []

    await _save_pattern(hass, name=_BUILTIN_EFFECT["name"], **_BUILT_IN)
    assert mock_api.save_effect.await_args.args[1]["id"] == _BUILTIN_EFFECT["id"]


async def test_pattern_is_not_saved_over_one_of_several_effects_with_its_name(
    hass, mock_api
):
    """With two effects answering to the name, there is no telling which is meant.

    One whose name matches letter for letter is the one meant.
    """
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    effects = [
        *device["effects"],
        {**device["effects"][0], "id": 7, "name": "New Year"},
    ]
    await _setup_integration(
        hass, mock_api, coordinator_data={MOCK_DEVICE_ID: {**device, "effects": effects}},
        entry_id="test_entry_save_twins", unique_id="test_client_id_save_twins",
    )
    with pytest.raises(ServiceValidationError, match="2 effects named 'new year'"):
        await _save_pattern(hass, **{**_OWN_PATTERN, "name": "new year"})
    assert mock_api.mock_calls == []

    await _save_pattern(hass, **{**_OWN_PATTERN, "name": "New Year"})
    assert mock_api.save_effect.await_args.args[1]["id"] == 7


@pytest.mark.parametrize(
    ("name", "problem"),
    [
        ("", "A pattern needs a name to be saved under."),
        ("Fire & Ice", "use letters, digits, spaces and apostrophes only."),
        ("A" * 17, "is 17 characters long; a pattern's name can have up to 16."),
        # A name the controller has, but not to the letter: saving it would
        # write the name anew, in a form the rules do not allow.
        ("st. patrick's day", "is 17 characters long"),
        ("ST. PATRICK'S DAY ", "is 17 characters long"),
        ("St. Pat", "use letters, digits, spaces and apostrophes only."),
    ],
)
async def test_name_outside_the_rules_is_refused_before_anything_is_sent(
    hass, mock_api, name, problem
):
    """A name new to the controller keeps to the rules, or nothing is saved.

    Odd characters and stray spaces in an effect's name are among the things
    that stop Trimlight's cloud reading a controller (API error 12006).
    """
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    effects = [
        *device["effects"],
        {**device["effects"][0], "id": 7, "name": "ST. PATRICK'S DAY"},
    ]
    await _setup_integration(
        hass, mock_api, coordinator_data={MOCK_DEVICE_ID: {**device, "effects": effects}},
        entry_id="test_entry_save_rules", unique_id="test_client_id_save_rules",
    )
    with pytest.raises(ServiceValidationError, match=re.escape(problem)):
        await _save_pattern(hass, **{**_OWN_PATTERN, "name": name})
    assert mock_api.mock_calls == []


async def test_effect_named_outside_the_rules_is_saved_over_under_its_own_name(
    hass, mock_api
):
    """An effect the controller has is changed under the name it has.

    Controllers hold effects with names Home Assistant would not give one: a
    full stop, or more characters than the limit. Saving over one writes no
    name the controller does not already have, as a change of its brightness
    never did, so it is let through, to the letter.
    """
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    effects = [
        *device["effects"],
        {**device["effects"][0], "id": 7, "name": "ST. PATRICK'S DAY"},
    ]
    await _setup_integration(
        hass, mock_api, coordinator_data={MOCK_DEVICE_ID: {**device, "effects": effects}},
        entry_id="test_entry_save_own_name", unique_id="test_client_id_save_own_name",
    )
    _note_commands(mock_api, [])  # A save over an effect answers with its id.

    await _save_pattern(hass, **{**_OWN_PATTERN, "name": "ST. PATRICK'S DAY"})

    mock_api.save_effect.assert_awaited_once_with(
        MOCK_DEVICE_ID, _stored(7, "ST. PATRICK'S DAY", _OWN_PATTERN_SENT)
    )
    mock_api.view_effect.assert_awaited_once_with(MOCK_DEVICE_ID, 7)
    assert _effect_list(hass) == ["NEW YEAR", "INDEPENDENCE DAY", "ST. PATRICK'S DAY"]
    assert (
        hass.states.get(_entity_id()).attributes.get(ATTR_EFFECT)
        == "ST. PATRICK'S DAY"
    )


async def test_effect_named_outside_the_rules_that_goes_meanwhile_is_not_made_anew(
    hass, mock_api, pauses, clock
):
    """Its name is let through only to save over the effect that has it.

    Here that effect leaves the controller's list (deleted or renamed in the
    Trimlight app) while a light that is off is brought on for the save. No
    new effect is made under a name the rules do not allow: nothing is saved,
    and the call says why.
    """
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    effects = [
        *device["effects"],
        {**device["effects"][0], "id": 7, "name": "ST. PATRICK'S DAY"},
    ]
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(effects=effects),
        entry_id="test_entry_save_gone", unique_id="test_client_id_save_gone",
    )
    _note_commands(mock_api, pauses)
    bring_on = mock_api.view_effect.side_effect

    async def view_effect(device_id, effect_id):
        await bring_on(device_id, effect_id)
        # What the next poll brings: the list without it.
        coordinator.data[MOCK_DEVICE_ID]["effects"] = effects[:-1]

    mock_api.view_effect.side_effect = view_effect

    with pytest.raises(HomeAssistantError, match="is no longer on the controller"):
        await _save_pattern(hass, **{**_OWN_PATTERN, "name": "ST. PATRICK'S DAY"})

    assert pauses[:2] == ["on", ("view", 1)]
    mock_api.save_effect.assert_not_awaited()


@pytest.mark.parametrize(
    ("given", "saved_as"),
    [
        # To the letter: saved over as it is, curved apostrophe and all.
        ("VALENTINE\u2019S DAY", "VALENTINE\u2019S DAY"),
        # Typed with the plain apostrophe: the same effect, and the name as
        # Home Assistant writes one.
        ("Valentine's Day", "Valentine's Day"),
    ],
)
async def test_effect_named_with_a_curved_apostrophe_is_not_saved_twice(
    hass, mock_api, given, saved_as
):
    """An apostrophe from a phone's keyboard does not make it another name.

    The Trimlight app is used on a phone, whose keyboard writes "\u2019"
    for an apostrophe. Saved under the same name typed elsewhere, the
    pattern takes that effect's place: next to it, the two would look like
    one effect saved twice.
    """
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    effects = [
        *device["effects"],
        {**device["effects"][0], "id": 7, "name": "VALENTINE\u2019S DAY"},
    ]
    await _setup_integration(
        hass, mock_api, coordinator_data={MOCK_DEVICE_ID: {**device, "effects": effects}},
        entry_id="test_entry_save_curved", unique_id="test_client_id_save_curved",
    )
    _note_commands(mock_api, [])  # A save over an effect answers with its id.

    await _save_pattern(hass, **{**_OWN_PATTERN, "name": given})

    mock_api.save_effect.assert_awaited_once_with(
        MOCK_DEVICE_ID, _stored(7, saved_as, _OWN_PATTERN_SENT)
    )
    assert _effect_list(hass) == ["NEW YEAR", "INDEPENDENCE DAY", saved_as]


async def test_new_pattern_that_got_no_answer_is_not_sent_again_blind(
    hass, mock_api, clock
):
    """A new effect whose save got no answer is not saved a second time.

    The cloud may have passed it on all the same, and the polled list would
    not show it for a while. A second save of that name would then leave two
    effects with one name on the controller. So the name is refused until a
    list fetched long enough afterwards says whether the effect is there,
    and from then on the pattern takes its place, or is saved as new.
    """
    coordinator = await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_save_lost", unique_id="test_client_id_save_lost",
    )
    mock_api.save_effect.side_effect = TrimlightApiError("Request timed out")
    with pytest.raises(HomeAssistantError, match="Failed to save the pattern on"):
        await _save_pattern(hass, **_GAME_DAY)
    assert "Game Day" not in _effect_list(hass)

    mock_api.save_effect.side_effect = None
    mock_api.save_effect.reset_mock()
    with pytest.raises(ServiceValidationError, match="cannot tell yet"):
        await _save_pattern(hass, **{**_GAME_DAY, "name": "GAME DAY"})
    # A list from inside the minute settles nothing.
    clock.now += 30
    await _poll(hass, coordinator, mock_api, switch_state=1)
    with pytest.raises(ServiceValidationError, match="cannot tell yet"):
        await _save_pattern(hass, **_GAME_DAY)
    mock_api.save_effect.assert_not_awaited()
    # Another pattern is saved as usual meanwhile.
    await _save_pattern(hass, **{**_GAME_DAY, "name": "Other"})
    mock_api.save_effect.reset_mock()

    # Nor does a list a minute on that the controller was not asked for.
    clock.now += _COMMAND_COOLDOWN
    mock_api.notify_update_shadow.return_value = False
    await _poll(hass, coordinator, mock_api, switch_state=1)
    with pytest.raises(ServiceValidationError, match="cannot tell yet"):
        await _save_pattern(hass, **_GAME_DAY)
    mock_api.save_effect.assert_not_awaited()
    mock_api.notify_update_shadow.return_value = True

    # The report asked for next shows the first save arrived after all.
    clock.now += 30
    arrived = _stored(41, "Game Day", _OWN_PATTERN_SENT)
    await _poll(
        hass, coordinator, mock_api, switch_state=1,
        effects=[*MOCK_DEVICE_DETAIL["effects"], arrived],
    )
    await _save_pattern(hass, **_GAME_DAY)
    assert mock_api.save_effect.await_args.args[1]["id"] == 41


async def test_new_pattern_refused_by_the_cloud_can_be_saved_again(hass, mock_api):
    """A save the cloud answered with a refusal made nothing, so nothing is in doubt."""
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_save_refused", unique_id="test_client_id_save_refused",
    )
    mock_api.save_effect.side_effect = TrimlightApiError(
        "API error 12999: Internal API error", code=12999
    )
    with pytest.raises(HomeAssistantError, match="Failed to save the pattern on"):
        await _save_pattern(hass, **_GAME_DAY)

    mock_api.save_effect.side_effect = None
    await _save_pattern(hass, **_GAME_DAY)
    assert mock_api.save_effect.await_args.args[1]["id"] == -1
    assert hass.states.get(_entity_id()).attributes.get(ATTR_EFFECT) == "Game Day"


@pytest.mark.parametrize("answer", [None, {}, {"id": None}, {"id": -1}])
async def test_new_pattern_saved_without_an_id_is_not_sent_again_blind(
    hass, mock_api, answer
):
    """A save answered without the effect's id fails, and is not repeated.

    The effect may be on the controller, under an id Home Assistant was not
    told, so it cannot be shown or found again by its id.
    """
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_save_no_id", unique_id="test_client_id_save_no_id",
    )
    mock_api.save_effect.return_value = answer
    with pytest.raises(HomeAssistantError, match="invalid id"):
        await _save_pattern(hass, **_GAME_DAY)

    mock_api.view_effect.assert_not_awaited()
    assert "Game Day" not in _effect_list(hass)
    mock_api.save_effect.return_value = {"id": 99}
    with pytest.raises(ServiceValidationError, match="cannot tell yet"):
        await _save_pattern(hass, **_GAME_DAY)
    mock_api.save_effect.assert_awaited_once()


async def test_pattern_that_was_saved_but_not_shown_says_so(hass, mock_api):
    """A pattern that was saved is saved, even when showing it then fails.

    The call fails, and says which of the two it was, so nobody saves the
    pattern again to be sure. It is in the effect list to be picked.
    """
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_save_dark", unique_id="test_client_id_save_dark",
    )
    mock_api.view_effect.side_effect = TrimlightApiError("Request timed out")

    with pytest.raises(
        HomeAssistantError, match=r"Saved 'Game Day' on .* but could not show it"
    ):
        await _save_pattern(hass, **_GAME_DAY)

    state = hass.states.get(_entity_id())
    assert "Game Day" in state.attributes["effect_list"]
    assert state.attributes.get(ATTR_EFFECT) != "Game Day"


async def test_saved_pattern_stays_listed_until_the_controllers_list_has_it(
    hass, mock_api, clock, caplog
):
    """The effect list keeps a saved pattern while the polled list lags behind.

    A list fetched within the minute after the save may not have caught up,
    so one without the pattern takes nothing away. The first list fetched
    after that minute is the controller's word on it.
    """
    coordinator = await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_save_lag", unique_id="test_client_id_save_lag",
    )
    await _save_pattern(hass, **_GAME_DAY)

    clock.now += 30
    await _poll(hass, coordinator, mock_api, switch_state=1)
    assert _effect_list(hass) == ["NEW YEAR", "INDEPENDENCE DAY", "Game Day"]

    clock.now += _COMMAND_COOLDOWN
    stored = _stored(99, "Game Day", _OWN_PATTERN_SENT)
    await _poll(
        hass, coordinator, mock_api, switch_state=1,
        effects=[*MOCK_DEVICE_DETAIL["effects"], stored], currentEffect=stored,
    )
    clock.now += _COMMAND_COOLDOWN
    await _poll(
        hass, coordinator, mock_api, switch_state=1,
        effects=[*MOCK_DEVICE_DETAIL["effects"], stored], currentEffect=stored,
    )
    state = hass.states.get(_entity_id())
    assert state.attributes["effect_list"] == [
        "NEW YEAR", "INDEPENDENCE DAY", "Game Day",
    ]
    assert state.attributes.get(ATTR_EFFECT) == "Game Day"
    assert "may not have stored it" not in caplog.text


async def test_pattern_the_controller_never_stored_goes_from_the_list_again(
    hass, mock_api, clock, caplog
):
    """A save the controller did not carry out is not shown as saved for good.

    The cloud answers a save with success, and an id, whether or not the
    controller stores anything. Once its list has had the time to catch up
    and still does not have the pattern, the list is believed, and the log
    says what happened to the effect.
    """
    coordinator = await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_save_never", unique_id="test_client_id_save_never",
    )
    await _save_pattern(hass, **_GAME_DAY)

    clock.now += _COMMAND_COOLDOWN + 1
    await _poll(hass, coordinator, mock_api, switch_state=1)

    assert _effect_list(hass) == ["NEW YEAR", "INDEPENDENCE DAY"]
    assert "does not list the pattern 'Game Day'" in caplog.text
    # Its name is free again once a report a minute on leaves it out as well.
    mock_api.save_effect.reset_mock()
    with pytest.raises(ServiceValidationError, match="cannot tell yet"):
        await _save_pattern(hass, **_GAME_DAY)
    clock.now += 30
    await _poll(hass, coordinator, mock_api, switch_state=1)
    with pytest.raises(ServiceValidationError, match="cannot tell yet"):
        await _save_pattern(hass, **_GAME_DAY)
    mock_api.save_effect.assert_not_awaited()
    clock.now += _COMMAND_COOLDOWN
    await _poll(hass, coordinator, mock_api, switch_state=1)
    await _save_pattern(hass, **_GAME_DAY)
    assert mock_api.save_effect.await_args.args[1]["id"] == -1


async def test_saved_pattern_is_kept_while_the_cloud_only_repeats_old_reports(
    hass, mock_api, clock, caplog
):
    """A list the controller was not asked to report for settles nothing.

    When the cloud does not take the request to report, the list it gives
    can be the one from before the save. Taking it at its word would drop
    the pattern and free its name, and saving the pattern again would then
    leave two effects of that name on the controller.
    """
    coordinator = await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_save_repeated", unique_id="test_client_id_save_repeated",
    )
    await _save_pattern(hass, **_GAME_DAY)
    saved_id = mock_api.save_effect.return_value["id"]

    mock_api.notify_update_shadow.return_value = False
    for _ in range(3):
        clock.now += 30
        await _poll(hass, coordinator, mock_api, switch_state=1)
    assert _effect_list(hass) == ["NEW YEAR", "INDEPENDENCE DAY", "Game Day"]
    assert "may not have stored it" not in caplog.text

    # Saving it again goes over the effect HA saved, not into a new one.
    await _save_pattern(hass, **{**_GAME_DAY, "speed": 200})
    assert mock_api.save_effect.await_args.args[1]["id"] == saved_id


async def test_pattern_left_out_of_one_report_is_not_saved_again_as_new(
    hass, mock_api, clock, caplog
):
    """A report that leaves a saved pattern out holds its name back for a minute.

    A controller that did not get the request to report answers with the
    report it sent before. If a later report has the pattern after all,
    saving it again goes over it.
    """
    coordinator = await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_save_late_report", unique_id="test_client_id_save_late_report",
    )
    await _save_pattern(hass, **_GAME_DAY)

    clock.now += _COMMAND_COOLDOWN + 1
    await _poll(hass, coordinator, mock_api, switch_state=1)
    assert "does not list the pattern 'Game Day'" in caplog.text
    mock_api.save_effect.reset_mock()
    with pytest.raises(ServiceValidationError, match="cannot tell yet"):
        await _save_pattern(hass, **_GAME_DAY)
    mock_api.save_effect.assert_not_awaited()

    clock.now += 30
    stored = _stored(99, "Game Day", _OWN_PATTERN_SENT)
    await _poll(
        hass, coordinator, mock_api, switch_state=1,
        effects=[*MOCK_DEVICE_DETAIL["effects"], stored],
    )
    assert _effect_list(hass) == ["NEW YEAR", "INDEPENDENCE DAY", "Game Day"]
    await _save_pattern(hass, **_GAME_DAY)
    assert mock_api.save_effect.await_args.args[1]["id"] == 99


async def test_pattern_stored_under_another_name_is_reported(
    hass, mock_api, clock, caplog
):
    """A name the controller changed is said in the log, where it can be found."""
    coordinator = await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_save_renamed", unique_id="test_client_id_save_renamed",
    )
    await _save_pattern(hass, **_GAME_DAY)

    clock.now += _COMMAND_COOLDOWN + 1
    await _poll(
        hass, coordinator, mock_api, switch_state=1,
        effects=[
            *MOCK_DEVICE_DETAIL["effects"],
            _stored(99, "GAME DA", _OWN_PATTERN_SENT),
        ],
    )
    assert "saved as 'Game Day' under the name 'GAME DA'" in caplog.text
    assert _effect_list(hass) == ["NEW YEAR", "INDEPENDENCE DAY", "GAME DA"]


async def test_save_pattern_is_checked_again_once_the_strip_has_come_on(
    hass, mock_api, pauses
):
    """What was safe to save when the call began is looked at again when it is sent.

    Bringing a strip on takes many seconds. If Home Assistant can no longer
    rely on the controller's list by then, the pattern is not saved. The
    light has been turned on, which Home Assistant goes on showing, and the
    call says why the pattern was not saved.
    """
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_save_late", unique_id="test_client_id_save_late",
    )

    async def list_goes_stale(seconds):
        coordinator.data[MOCK_DEVICE_ID]["_detail_stale"] = True

    with (
        patch("custom_components.trimlight_edge.light._pause", list_goes_stale),
        pytest.raises(HomeAssistantError, match="may be out of date"),
    ):
        await _save_pattern(hass, **_GAME_DAY)

    mock_api.save_effect.assert_not_awaited()
    assert hass.states.get(_entity_id()).state == STATE_ON


async def test_second_try_at_a_save_from_off_changes_the_effect_it_made(
    hass, mock_api, pauses, clock
):
    """A save sent again, because the controller reports it is off, makes no twin.

    The second try finds the effect the first one made, in Home Assistant's
    own record of it, and saves over that.
    """
    coordinator = await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_save_again", unique_id="test_client_id_save_again",
    )
    _note_commands(mock_api, pauses)
    await _save_pattern(hass, **_GAME_DAY)
    pauses.clear()

    clock.now += _CONFIRM_AFTER + 1
    await _poll(hass, coordinator, mock_api, switch_state=0)

    assert [step for step in pauses if step[0] == "save"] == [("save", 99, 200)]
    assert _effect_list(hass).count("Game Day") == 1


async def test_get_patterns_describes_each_saved_effect(hass, mock_api):
    """Each effect comes back in the fields save_pattern would take for it."""
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    zoned = {
        "id": 5, "name": "ZONED", "category": 1, "mode": 3, "speed": 10,
        "brightness": 0,
        "pixels": [
            {"index": 0, "count": 26, "color": 0xFF0000, "disable": False},
            {"index": 1, "count": 18, "color": 0, "disable": True},
            {"index": 2, "count": 0, "color": 0x00FF00, "disable": False},
            {"index": 3, "count": 90, "color": 0x0000FF, "disable": False},
        ],
    }
    await _setup_integration(
        hass, mock_api,
        coordinator_data={
            MOCK_DEVICE_ID: {
                **device,
                "effects": [*device["effects"], _BUILTIN_EFFECT, zoned, _COLOUR_SLOT],
                "overlayEffects": [{"overlayType": 0, "targetEffect": 5}],
            }
        },
        entry_id="test_entry_get", unique_id="test_client_id_get",
    )
    response = await _get_patterns(hass)

    by_name = {pattern["name"]: pattern for pattern in response["patterns"]}
    assert list(by_name) == [
        "NEW YEAR", "INDEPENDENCE DAY", _BUILTIN_EFFECT["name"], "ZONED",
        HA_COLOR_EFFECT_NAME,
    ]
    assert by_name["INDEPENDENCE DAY"] == {
        "name": "INDEPENDENCE DAY",
        "colors": ["#FF0000", "#FFFFFF", "#0000FF"],
        "counts": [5, 5, 5],
        "mode": 0,
        "speed": 127,
        "brightness": 255,
        "in_use": False,
        "snow": False,
        "lightning": False,
    }
    assert by_name[_BUILTIN_EFFECT["name"]] == {
        "name": _BUILTIN_EFFECT["name"],
        "builtin": _BUILTIN_EFFECT["mode"],
        "pixel_len": _BUILTIN_EFFECT["pixelLen"],
        "reverse": _BUILTIN_EFFECT["reverse"],
        "speed": _BUILTIN_EFFECT["speed"],
        "brightness": _BUILTIN_EFFECT["brightness"],
        "in_use": False,
        "snow": False,
        "lightning": False,
    }
    # A section the pattern passes by, an entry that lights nothing, and one
    # longer than save_pattern takes, which the Trimlight app allows. Lightning
    # plays over it, which does not make it an effect in use.
    assert by_name["ZONED"] == {
        "name": "ZONED",
        "colors": ["#FF0000", "skip", "#0000FF"],
        "counts": [26, 18, 90],
        "mode": 3,
        "speed": 10,
        "brightness": 0,
        "in_use": False,
        "snow": False,
        "lightning": True,
    }
    assert response["count"] == 5
    assert response["max_patterns"] == PATTERN_MAX_SAVED
    assert response["reserved_names"] == [HA_COLOR_EFFECT_NAME]
    assert response["problem"] is None
    assert response["overlays_problem"] is None
    assert response["on_timer"] is False
    assert mock_api.mock_calls == []


async def test_get_patterns_says_which_effects_the_controller_uses(hass, mock_api):
    """An effect a timer or the rotation uses is marked as in use.

    Snow or lightning over an effect is said apart: those can be turned off
    from Home Assistant, a timer cannot.
    """
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    spare = {**device["effects"][0], "id": 3, "name": "SPARE"}
    await _setup_integration(
        hass, mock_api,
        coordinator_data={
            MOCK_DEVICE_ID: {
                **device,
                "switchState": 2,
                "effects": [*device["effects"], spare],
                "daily": [{**_daily_entry((18, 0), (23, 0)), "effectId": 200}],
                "combinedEffect": {"effectIds": [2], "interval": 5},
                "overlayEffects": [{"overlayType": 1, "targetEffect": 1}],
            }
        },
        entry_id="test_entry_get_used", unique_id="test_client_id_get_used",
    )
    response = await _get_patterns(hass)

    assert {
        p["name"]: (p["in_use"], p["snow"], p["lightning"])
        for p in response["patterns"]
    } == {
        "NEW YEAR": (False, True, False),
        "INDEPENDENCE DAY": (True, False, False),
        "SPARE": (False, False, False),
    }
    assert response["on_timer"] is True


async def test_get_patterns_says_when_the_list_cannot_be_relied_on(hass, mock_api):
    """The designer is told why nothing can be saved or deleted, when so."""
    device = {**MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID], "_detail_stale": True}
    await _setup_integration(
        hass, mock_api, coordinator_data={MOCK_DEVICE_ID: device},
        entry_id="test_entry_get_stale", unique_id="test_client_id_get_stale",
    )
    response = await _get_patterns(hass)

    assert "may be out of date" in response["problem"]
    assert [p["name"] for p in response["patterns"]] == [
        "NEW YEAR", "INDEPENDENCE DAY",
    ]


async def test_get_patterns_leaves_out_effects_that_cannot_be_named_or_shown(
    hass, mock_api
):
    """An effect with no id, or no name, is nothing the designer can work on."""
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    await _setup_integration(
        hass, mock_api,
        coordinator_data={
            MOCK_DEVICE_ID: {
                **device,
                "effects": [
                    {"name": "No id", "category": 1, "pixels": []},
                    {"id": 8, "name": None},
                    {"id": 9, "name": "Odd", "mode": "fast", "speed": 999},
                ],
            }
        },
        entry_id="test_entry_get_odd", unique_id="test_client_id_get_odd",
    )
    response = await _get_patterns(hass)

    # An effect that is neither kind comes back with its name alone.
    assert response["patterns"] == [
        {"name": "Odd", "in_use": False, "snow": False, "lightning": False}
    ]
    # All three take up one of the places the controller has for effects.
    assert response["count"] == 3


async def test_delete_pattern_deletes_the_effect_and_sees_it_gone(
    hass, mock_api, pauses, clock
):
    """A delete is sent on its own, and the controller's list is read after it.

    No power-on goes ahead of it, as one goes ahead of everything else: a
    delete changes nothing about what the lights are doing, a light its timer
    has lit included. Five seconds on the controller is asked to report, and
    the call returns once its list no longer has the effect.
    """
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_delete", unique_id="test_client_id_delete",
    )
    _note_commands(mock_api, pauses)
    _controller_takes_deletes(mock_api, pauses)
    pauses.clear()

    await _delete_pattern(hass, "INDEPENDENCE DAY")

    assert pauses == [("delete", 2), *_LOOK]
    mock_api.delete_effect.assert_awaited_once_with(MOCK_DEVICE_ID, 2)
    state = hass.states.get(_entity_id())
    assert state.attributes["effect_list"] == ["NEW YEAR"]
    assert state.state == STATE_ON
    response = await _get_patterns(hass)
    assert [p["name"] for p in response["patterns"]] == ["NEW YEAR"]
    assert response["problem"] is None


async def test_delete_pattern_looks_again_while_the_list_lags(
    hass, mock_api, pauses, clock
):
    """The effect list lags a delete, so one look that still has it settles nothing."""
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_delete_lag", unique_id="test_client_id_delete_lag",
    )
    _controller_takes_deletes(mock_api, pauses, slow=1)
    pauses.clear()

    await _delete_pattern(hass, "INDEPENDENCE DAY")

    assert pauses == [("delete", 2), *_LOOK, *_LOOK]
    assert _effect_list(hass) == ["NEW YEAR"]


async def test_delete_the_controller_did_not_act_on_fails(
    hass, mock_api, pauses, clock
):
    """The cloud answers a delete with success whether or not it is carried out.

    So the answer is not what the call goes by. An effect the controller
    still lists after the last look was not deleted: the call says so, the
    effect stays in the effect list, and it can be deleted again, which is
    safe now that the list was read since.
    """
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_delete_deaf", unique_id="test_client_id_delete_deaf",
    )
    _controller_takes_deletes(mock_api, pauses, acts=False)
    pauses.clear()

    with pytest.raises(
        HomeAssistantError, match="still lists 'INDEPENDENCE DAY' after the delete"
    ):
        await _delete_pattern(hass, "INDEPENDENCE DAY")

    assert pauses == [("delete", 2), *(_LOOK * _DELETE_LOOKS)]
    assert _effect_list(hass) == ["NEW YEAR", "INDEPENDENCE DAY"]
    assert (await _get_patterns(hass))["problem"] is None

    _controller_takes_deletes(mock_api, pauses)
    await _delete_pattern(hass, "INDEPENDENCE DAY")
    assert _effect_list(hass) == ["NEW YEAR"]


async def test_delete_keeps_clear_of_the_command_before_it(
    hass, mock_api, pauses, clock
):
    """A delete is sent five seconds behind the command before it, as measured.

    Two deletes 1.3 s apart were both answered with success, and only the
    first was carried out. The looks at the list take longer than that, so
    what follows a delete needs no wait of its own.
    """
    spare = {**MOCK_DEVICE_DETAIL["effects"][0], "id": 3, "name": "SPARE"}
    effects = [*MOCK_DEVICE_DETAIL["effects"], spare]
    mock_api.get_device.return_value = {**MOCK_DEVICE_DETAIL, "effects": effects}
    await _setup_integration(
        hass, mock_api,
        coordinator_data={
            MOCK_DEVICE_ID: {**MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID], "effects": effects}
        },
        entry_id="test_entry_delete_clear", unique_id="test_client_id_delete_clear",
    )
    _note_commands(mock_api, pauses)
    _controller_takes_deletes(mock_api, pauses)

    await _turn_on(hass, **{ATTR_EFFECT: "NEW YEAR"})
    clock.now += 1.5
    await _delete_pattern(hass, "INDEPENDENCE DAY")
    await _delete_pattern(hass, "SPARE")
    await _turn_off(hass)

    assert pauses == [
        "on", ("view", 1),
        ("light", _DELETE_CLEARANCE - 1.5),
        ("delete", 2), *_LOOK,
        ("delete", 3), *_LOOK,
        "off",
    ]
    assert _effect_list(hass) == ["NEW YEAR"]


async def test_delete_that_got_no_answer_is_settled_by_the_list(
    hass, mock_api, pauses, clock
):
    """A delete is sent once, and the list says what a lost answer could not.

    The cloud may have passed the delete on before the connection dropped.
    Sending it again blind is not how to find out: the list is. Gone from
    there, the effect was deleted, and the call succeeds.
    """
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_delete_quiet", unique_id="test_client_id_delete_quiet",
    )
    _controller_takes_deletes(
        mock_api, pauses, answer=TrimlightApiError("Request timed out")
    )
    pauses.clear()

    await _delete_pattern(hass, "INDEPENDENCE DAY")

    assert pauses == [("delete", 2), *_LOOK]
    assert _effect_list(hass) == ["NEW YEAR"]


async def test_delete_that_got_no_answer_and_did_nothing_fails_with_the_reason(
    hass, mock_api, pauses, clock
):
    """Still listed after a delete the cloud never answered: that is the failure."""
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_delete_lost", unique_id="test_client_id_delete_lost",
    )
    _controller_takes_deletes(
        mock_api, acts=False, answer=TrimlightApiError("Request timed out")
    )

    with pytest.raises(
        HomeAssistantError,
        match=r"Failed to delete 'INDEPENDENCE DAY' from .*: Request timed out",
    ):
        await _delete_pattern(hass, "INDEPENDENCE DAY")

    assert _effect_list(hass) == ["NEW YEAR", "INDEPENDENCE DAY"]
    mock_api.delete_effect.assert_awaited_once()


async def test_delete_the_cloud_refuses_fails_at_once(hass, mock_api, pauses, clock):
    """A delete the cloud refuses reached no controller, so there is nothing to look for."""
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_delete_fails", unique_id="test_client_id_delete_fails",
    )
    _controller_takes_deletes(
        mock_api, pauses, acts=False,
        answer=TrimlightApiError("API error 12999: Internal API error", code=12999),
    )
    pauses.clear()

    with pytest.raises(
        HomeAssistantError, match=r"Failed to delete 'INDEPENDENCE DAY' from .*12999"
    ):
        await _delete_pattern(hass, "INDEPENDENCE DAY")

    assert pauses == [("delete", 2)]
    assert _effect_list(hass) == ["NEW YEAR", "INDEPENDENCE DAY"]
    assert (await _get_patterns(hass))["problem"] is None


@pytest.mark.parametrize("still_there", [False, True])
async def test_delete_that_could_not_be_checked_holds_back_other_changes(
    hass, mock_api, pauses, clock, caplog, still_there
):
    """With no list to see the delete in, nothing else on the controller is changed.

    Whether the effect is gone is not known, and neither is whether the ids
    Home Assistant has for the other effects are still theirs: an effect is
    saved over, and deleted, by its id. So until a list the controller was
    asked for after the delete arrives, patterns are neither saved nor
    deleted, and the designer is told why. That list then settles it.
    """
    coordinator = await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_delete_blind", unique_id="test_client_id_delete_blind",
    )
    _controller_takes_deletes(mock_api, pauses, acts=not still_there)
    mock_api.get_device.side_effect = TrimlightApiError("Request timed out")
    pauses.clear()

    with pytest.raises(HomeAssistantError, match="could not read the controller's effects"):
        await _delete_pattern(hass, "INDEPENDENCE DAY")

    assert pauses == [("delete", 2), *(_LOOK * _DELETE_LOOKS)]
    not_known = "has not been able to read its effects since"
    assert not_known in (await _get_patterns(hass))["problem"]
    with pytest.raises(ServiceValidationError, match=not_known):
        await _save_pattern(hass, **_GAME_DAY)
    with pytest.raises(ServiceValidationError, match=not_known):
        await _delete_pattern(hass, "NEW YEAR")
    # A brightness and a colour are saved into an effect by its id as well.
    with pytest.raises(ServiceValidationError, match=not_known):
        await _turn_on(hass, **{ATTR_BRIGHTNESS: 120})
    with pytest.raises(ServiceValidationError, match=not_known):
        await _turn_on(hass, **{ATTR_EFFECT: "NEW YEAR", ATTR_BRIGHTNESS: 120})
    with pytest.raises(ServiceValidationError, match=not_known):
        await _turn_on(hass, **{ATTR_HS_COLOR: (0.0, 100.0)})
    mock_api.save_effect.assert_not_awaited()
    mock_api.delete_effect.assert_awaited_once()
    # What saves nothing is sent as ever.
    await _turn_on(hass, **{ATTR_EFFECT: "NEW YEAR"})
    mock_api.view_effect.assert_awaited_once_with(MOCK_DEVICE_ID, 1)
    mock_api.save_effect.assert_not_awaited()

    # The cloud answers again, and the next poll brings the list.
    mock_api.get_device.side_effect = None
    effects = MOCK_DEVICE_DETAIL["effects"][: 2 if still_there else 1]
    await _poll(hass, coordinator, mock_api, switch_state=1, effects=effects)

    assert (await _get_patterns(hass))["problem"] is None
    assert ("still lists the effect 'INDEPENDENCE DAY'" in caplog.text) is still_there
    await _save_pattern(hass, **_GAME_DAY)
    mock_api.save_effect.assert_awaited_once()


async def test_list_from_before_a_delete_does_not_settle_it(
    hass, mock_api, pauses, clock
):
    """A poll that is kept away brings no news, and is not taken for any.

    While another light of the account is coming on, the poll sends nothing
    and every light keeps the data it had. That is no word on the delete.
    """
    coordinator = await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_delete_held", unique_id="test_client_id_delete_held",
    )
    await _poll(hass, coordinator, mock_api, switch_state=1)
    _controller_takes_deletes(mock_api, pauses)
    coordinator.leave_alone("another_device", 600)

    with pytest.raises(HomeAssistantError, match="could not read the controller's effects"):
        await _delete_pattern(hass, "INDEPENDENCE DAY")

    assert "has not been able to read" in (await _get_patterns(hass))["problem"]
    mock_api.get_devices.assert_awaited_once()  # The poll before the delete.


async def test_delete_pattern_needs_the_light_on(hass, mock_api):
    """A controller that is off is not sent a delete it would not act on.

    It acts on a command only as part of a turn-on, and a delete on its own
    is not one: the cloud would answer success, and the effect would stay.
    """
    await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_delete_off", unique_id="test_client_id_delete_off",
    )
    with pytest.raises(ServiceValidationError, match="Turn the light on"):
        await _delete_pattern(hass, "INDEPENDENCE DAY")

    assert mock_api.mock_calls == []
    assert _effect_list(hass) == ["NEW YEAR", "INDEPENDENCE DAY"]


@pytest.mark.parametrize(
    ("uses", "what"),
    [
        ({"daily": [{**_daily_entry((18, 0), (23, 0)), "effectId": 2}]}, "a daily timer"),
        (
            {
                "daily": [
                    {**_daily_entry((18, 0), (23, 0), enable=False), "effectId": 2}
                ]
            },
            "a daily timer",
        ),
        (
            {
                "calendar": [
                    {
                        **_calendar_entry((12, 1), (12, 31), (18, 0), (23, 0)),
                        "effectId": 2,
                    }
                ]
            },
            "a calendar event",
        ),
        (
            {"combinedEffect": {"effectIds": [1, 2], "interval": 5}},
            "the rotation of patterns",
        ),
    ],
)
async def test_effect_the_controller_uses_is_not_deleted(hass, mock_api, uses, what):
    """An effect a timer or the rotation names is left where it is.

    The Trimlight app refuses to delete one ("pattern is being used"). What a
    controller does with a timer whose effect is gone is not known, so it is
    not found out on somebody's house. A timer that is switched off still
    names its effect.
    """
    device = {**MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID], **uses}
    await _setup_integration(
        hass, mock_api, coordinator_data={MOCK_DEVICE_ID: device},
        entry_id="test_entry_delete_used", unique_id="test_client_id_delete_used",
    )
    with pytest.raises(ServiceValidationError, match=f"is used by {what}"):
        await _delete_pattern(hass, "INDEPENDENCE DAY")

    assert mock_api.mock_calls == []


@pytest.mark.parametrize("overlay_type", [0, 1])
async def test_effect_with_snow_or_lightning_is_not_deleted(
    hass, mock_api, overlay_type
):
    """An effect snow or lightning plays over is kept until those are off.

    What a controller does with an overlay whose effect is gone is not known.
    Unlike a timer, an overlay can be turned off from Home Assistant, so the
    refusal says how; the designer card does it ahead of a delete.
    """
    device = {
        **MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID],
        "overlayEffects": [{"overlayType": overlay_type, "targetEffect": 2}],
    }
    await _setup_integration(
        hass, mock_api, coordinator_data={MOCK_DEVICE_ID: device},
        entry_id="test_entry_delete_overlay",
        unique_id="test_client_id_delete_overlay",
    )
    with pytest.raises(
        ServiceValidationError,
        match=r"has snow or lightning played over it on the controller\. Turn",
    ):
        await _delete_pattern(hass, "INDEPENDENCE DAY")

    assert mock_api.mock_calls == []


async def test_effect_the_lights_are_showing_is_not_deleted(hass, mock_api):
    """The effect on the strip is not deleted from under it.

    What a controller does then was never measured: the lab moved the strip
    on to another effect before it deleted its own. Once the strip shows
    something else, the effect can go.
    """
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_delete_showing",
        unique_id="test_client_id_delete_showing",
    )
    await _turn_on(hass, **{ATTR_EFFECT: "INDEPENDENCE DAY"})
    mock_api.reset_mock()

    with pytest.raises(ServiceValidationError, match="is what the lights are showing"):
        await _delete_pattern(hass, "INDEPENDENCE DAY")
    assert mock_api.mock_calls == []

    _controller_takes_deletes(mock_api)
    await _show_pattern(hass, **_OWN_PATTERN)
    await _delete_pattern(hass, "INDEPENDENCE DAY")
    mock_api.delete_effect.assert_awaited_once_with(MOCK_DEVICE_ID, 2)
    # It is not what a turn-on brings back, either.
    assert _entity(hass)._remembered_effect_name is None
    assert _effect_list(hass) == ["NEW YEAR"]


async def test_delete_pattern_refuses_what_it_cannot_delete_safely(hass, mock_api):
    """No such effect, the colour picker's own, or a list that may be out of date."""
    device = MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID]
    coordinator = await _setup_integration(
        hass, mock_api,
        coordinator_data={
            MOCK_DEVICE_ID: {**device, "effects": [*device["effects"], _COLOUR_SLOT]}
        },
        entry_id="test_entry_delete_refused",
        unique_id="test_client_id_delete_refused",
    )
    with pytest.raises(ServiceValidationError, match="Effect 'CARS' not found"):
        await _delete_pattern(hass, "CARS")
    # A name is taken as it is written: this one is not the effect's.
    with pytest.raises(ServiceValidationError, match="not found"):
        await _delete_pattern(hass, "Independence Day")
    with pytest.raises(ServiceValidationError, match="colour picker"):
        await _delete_pattern(hass, HA_COLOR_EFFECT_NAME)

    coordinator.data[MOCK_DEVICE_ID]["_detail_stale"] = True
    with pytest.raises(ServiceValidationError, match="may be out of date"):
        await _delete_pattern(hass, "INDEPENDENCE DAY")

    assert mock_api.mock_calls == []


async def test_name_of_a_deleted_effect_is_free_at_once(hass, mock_api):
    """The list that showed the effect gone is the word on its name as well."""
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_delete_reuse", unique_id="test_client_id_delete_reuse",
    )
    _controller_takes_deletes(mock_api)
    await _delete_pattern(hass, "INDEPENDENCE DAY")

    await _save_pattern(hass, **{**_OWN_PATTERN, "name": "Independence Day"})

    assert mock_api.save_effect.await_args.args[1]["id"] == -1
    assert _effect_list(hass) == ["NEW YEAR", "Independence Day"]


def _controller_lists_after(mock_api, effect, reports):
    """Have the mocked controller list ``effect`` too, once it has reported this often.

    The effect list lags a save. Call it after ``_controller_takes_deletes``,
    which it leaves in charge of what a delete does to the list.
    """
    inner = mock_api.get_device.side_effect
    asked = 0

    async def get_device(device_id):
        nonlocal asked
        if asked == reports:
            detail = mock_api.get_device.return_value
            mock_api.get_device.return_value = {
                **detail, "effects": [*detail["effects"], effect]
            }
        asked += 1
        return await inner(device_id)

    mock_api.get_device.side_effect = get_device


@pytest.mark.parametrize("lag", [0, 1])
async def test_pattern_saved_a_moment_ago_is_seen_in_the_list_before_it_is_deleted(
    hass, mock_api, pauses, clock, lag
):
    """A delete says something only about an effect the controller's list had.

    A pattern saved moments ago is known from Home Assistant's own record of
    the save alone: the polled list lags a save, and the cloud answers one
    with an id whether or not the controller stored anything. Such an effect
    not being in the list after a delete would prove nothing. So the list is
    read first, again if need be, until it has the pattern. Then the delete
    is sent, by the id the save came back with, and looked for as ever.
    """
    await _setup_integration(
        hass, mock_api,
        entry_id=f"test_entry_delete_fresh_{lag}",
        unique_id=f"test_client_id_delete_fresh_{lag}",
    )
    _note_commands(mock_api, pauses)
    _controller_takes_deletes(mock_api, pauses)
    await _save_pattern(hass, **_GAME_DAY)
    await _turn_on(hass, **{ATTR_EFFECT: "NEW YEAR"})
    _controller_lists_after(
        mock_api, _stored(99, "Game Day", _OWN_PATTERN_SENT), reports=lag
    )
    pauses.clear()

    await _delete_pattern(hass, "Game Day")

    read = ("poll", SHADOW_SETTLE)
    assert pauses == [
        ("light", _DELETE_CLEARANCE),
        read,
        *([("light", _DELETE_CLEARANCE), read] * lag),
        ("delete", 99),
        *_LOOK,
    ]
    assert _effect_list(hass) == ["NEW YEAR", "INDEPENDENCE DAY"]
    assert [p["name"] for p in (await _get_patterns(hass))["patterns"]] == [
        "NEW YEAR", "INDEPENDENCE DAY",
    ]


@pytest.mark.parametrize("listed_as", [None, "GAME DA"])
async def test_pattern_the_list_does_not_bear_out_is_not_sent_a_delete(
    hass, mock_api, pauses, clock, listed_as
):
    """Without the pattern in the controller's list, a delete could not be checked.

    The controller may never have stored it, or may have stored it under a
    name it cut short. Either way the list would not have the id under that
    name after a delete whatever the delete did, and "deleted" would be said
    of an effect that is still there. Nothing is sent, and the call says why.
    """
    await _setup_integration(
        hass, mock_api,
        entry_id=f"test_entry_delete_unseen_{listed_as}",
        unique_id=f"test_client_id_delete_unseen_{listed_as}",
    )
    _note_commands(mock_api, pauses)
    _controller_takes_deletes(mock_api, pauses)
    await _save_pattern(hass, **_GAME_DAY)
    await _turn_on(hass, **{ATTR_EFFECT: "NEW YEAR"})
    if listed_as is not None:
        _controller_lists_after(
            mock_api, _stored(99, listed_as, _OWN_PATTERN_SENT), reports=0
        )
    pauses.clear()

    with pytest.raises(
        ServiceValidationError,
        match=r"saved 'Game Day' moments ago.*does not show it under that name",
    ):
        await _delete_pattern(hass, "Game Day")

    read = ("poll", SHADOW_SETTLE)
    assert pauses == [
        ("light", _DELETE_CLEARANCE),
        read,
        *([("light", _DELETE_CLEARANCE), read] * (_DELETE_LOOKS - 1)),
    ]
    mock_api.delete_effect.assert_not_awaited()
    # Nothing was sent, so nothing is in doubt.
    assert (await _get_patterns(hass))["problem"] is None


async def test_colour_pickers_effect_is_found_again_by_name_after_a_delete(
    hass, mock_api
):
    """The id Home Assistant holds for the colour picker's effect is checked too.

    A colour is saved over that effect by its id. The list read after a
    delete has the controller's ids as they are now, so the effect is looked
    up in it by its name. An id that has gone to the effect just deleted, or
    to a pattern just saved, is no longer the colour picker's.
    """
    effects = [*MOCK_DEVICE_DETAIL["effects"], _COLOUR_SLOT]
    mock_api.get_device.return_value = {**MOCK_DEVICE_DETAIL, "effects": effects}
    await _setup_integration(
        hass, mock_api,
        coordinator_data={
            MOCK_DEVICE_ID: {**MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID], "effects": effects}
        },
        entry_id="test_entry_delete_slot", unique_id="test_client_id_delete_slot",
    )
    _controller_takes_deletes(mock_api)
    entity = _entity(hass)

    entity._color_effect_id = 2
    await _delete_pattern(hass, "INDEPENDENCE DAY")
    assert entity._color_effect_id == _COLOUR_SLOT["id"]

    entity._color_effect_id = 99
    await _save_pattern(hass, **_GAME_DAY)
    assert entity._color_effect_id is None


async def test_designer_actions_reach_the_lights_of_every_account(hass, mock_api):
    """The actions are registered once, and find each account's lights."""
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_designer_first",
        unique_id="test_client_id_designer_first",
    )
    other_id = "device_xyz789"
    other = {
        other_id: {
            **MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID],
            "deviceId": other_id,
            "name": "Back Yard",
        }
    }
    await _setup_integration(
        hass, mock_api, coordinator_data=other,
        entry_id="test_entry_designer_second",
        unique_id="test_client_id_designer_second",
    )
    for service in (
        SERVICE_SAVE_PATTERN, SERVICE_DELETE_PATTERN, SERVICE_GET_PATTERNS,
    ):
        assert hass.services.has_service(DOMAIN, service)

    await hass.services.async_call(
        DOMAIN, SERVICE_SAVE_PATTERN,
        {"entity_id": "light.back_yard", **_GAME_DAY},
        blocking=True,
    )
    assert mock_api.save_effect.await_args.args[0] == other_id
    response = await hass.services.async_call(
        DOMAIN, SERVICE_GET_PATTERNS,
        {"entity_id": [_entity_id(), "light.back_yard"]},
        blocking=True, return_response=True,
    )
    assert [p["name"] for p in response["light.back_yard"]["patterns"]] == [
        "NEW YEAR", "INDEPENDENCE DAY", "Game Day",
    ]
    assert [p["name"] for p in response[_entity_id()]["patterns"]] == [
        "NEW YEAR", "INDEPENDENCE DAY",
    ]


# --------------------------------------------------------------------------- #
# Snow and lightning                                                            #
# --------------------------------------------------------------------------- #

_SNOW, _LIGHTNING = 1, 0


def _overlay_list(*entries):
    """Return overlays as the controller reports them, from (type, effect) pairs."""
    return [{"overlayType": kind, "targetEffect": target} for kind, target in entries]


async def _setup_with_overlays(hass, mock_api, overlays, key, **device):
    """Set up the test device, reporting ``overlays``, and return the coordinator."""
    mock_api.get_device.return_value = {
        **MOCK_DEVICE_DETAIL, "overlayEffects": overlays, **device
    }
    return await _setup_integration(
        hass, mock_api,
        coordinator_data={
            MOCK_DEVICE_ID: {
                **MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID],
                "overlayEffects": overlays,
                **device,
            }
        },
        entry_id=f"test_entry_{key}", unique_id=f"test_client_id_{key}",
    )


def _controller_takes_overlays(
    mock_api, timeline=None, *, acts=True, slow=0, answer=None
):
    """Have the mocked controller carry out the snow and lightning it is sent, or not.

    The list it acts on is the one it reports from then on, or only after
    ``slow`` more reports. Without ``acts`` it keeps the list it had, and the
    cloud answers success all the same, unless ``answer`` is an error to
    answer with. Each list sent is noted in ``timeline`` as (type, effect)
    pairs, given one. Chains on to what ``get_device`` did before.
    """
    inner = mock_api.get_device.side_effect
    taken = {"list": None, "left": 0}

    async def set_overlays(device_id, overlays):
        if timeline is not None:
            timeline.append(
                ("overlays", [(o["overlayType"], o["targetEffect"]) for o in overlays])
            )
        if acts:
            taken["list"], taken["left"] = overlays, slow
        if answer is not None:
            raise answer

    async def get_device(device_id):
        if inner is not None:
            detail = await inner(device_id)
        else:
            detail = mock_api.get_device.return_value
        if taken["list"] is None:
            return detail
        if taken["left"] > 0:
            taken["left"] -= 1
            return detail
        return {**detail, "overlayEffects": taken["list"]}

    mock_api.set_overlays.side_effect = set_overlays
    mock_api.get_device.side_effect = get_device


async def _set_overlays(hass, name, **fields):
    await hass.services.async_call(
        DOMAIN, SERVICE_SET_OVERLAYS, {"entity_id": _entity_id(), "name": name, **fields},
        blocking=True,
    )


def _overlays_of(patterns, name):
    (pattern,) = [p for p in patterns["patterns"] if p["name"] == name]
    return pattern["snow"], pattern["lightning"]


async def test_set_overlays_sends_the_whole_list_and_sees_it_carried_out(
    hass, mock_api, pauses, clock
):
    """Snow goes on for one effect, and every other effect keeps what it had.

    The API only takes the controller's list whole, so it goes back with the
    lightning on NEW YEAR in it. It is sent the way a delete is: on its own,
    and then looked for in the controller's report, which settles it.
    """
    await _setup_with_overlays(
        hass, mock_api, _overlay_list((_LIGHTNING, 1)), "overlays_on"
    )
    _note_commands(mock_api, pauses)
    _controller_takes_overlays(mock_api, pauses)
    pauses.clear()

    await _set_overlays(hass, "INDEPENDENCE DAY", snow=True)

    assert pauses == [*_READ_FIRST, ("overlays", [(_LIGHTNING, 1), (_SNOW, 2)]), *_LOOK]
    mock_api.set_overlays.assert_awaited_once_with(
        MOCK_DEVICE_ID, _overlay_list((_LIGHTNING, 1), (_SNOW, 2))
    )
    patterns = await _get_patterns(hass)
    assert _overlays_of(patterns, "INDEPENDENCE DAY") == (True, False)
    assert _overlays_of(patterns, "NEW YEAR") == (False, True)
    assert patterns["overlays_problem"] is None
    # Nothing else was sent, and the light is as it was.
    mock_api.set_switch_state.assert_not_awaited()
    mock_api.save_effect.assert_not_awaited()
    assert hass.states.get(_entity_id()).state == STATE_ON


async def test_set_overlays_leaves_alone_what_is_not_named(hass, mock_api, pauses, clock):
    """An overlay the call does not name stays as the controller has it."""
    await _setup_with_overlays(
        hass, mock_api, _overlay_list((_SNOW, 1), (_LIGHTNING, 1), (_SNOW, 2)),
        "overlays_keep",
    )
    _controller_takes_overlays(mock_api, pauses)
    pauses.clear()

    await _set_overlays(hass, "NEW YEAR", lightning=False)

    assert pauses == [*_READ_FIRST, ("overlays", [(_SNOW, 1), (_SNOW, 2)]), *_LOOK]
    assert _overlays_of(await _get_patterns(hass), "NEW YEAR") == (True, False)


async def test_set_overlays_already_so_sends_nothing(hass, mock_api, pauses, clock):
    """Overlays that are already as asked are not sent again."""
    await _setup_with_overlays(
        hass, mock_api, _overlay_list((_SNOW, 2)), "overlays_same"
    )
    _controller_takes_overlays(mock_api, pauses)
    pauses.clear()

    await _set_overlays(hass, "INDEPENDENCE DAY", snow=True, lightning=False)

    assert pauses == _READ_FIRST
    mock_api.set_overlays.assert_not_awaited()


async def test_set_overlays_needs_snow_or_lightning(hass, mock_api):
    """A call that names neither has nothing to do, and says so."""
    await _setup_with_overlays(hass, mock_api, [], "overlays_neither")

    with pytest.raises(ServiceValidationError, match="Say whether 'snow', 'lightning'"):
        await _set_overlays(hass, "NEW YEAR")
    mock_api.set_overlays.assert_not_awaited()


@pytest.mark.parametrize(
    ("device", "name", "match"),
    [
        ({}, "NOT THERE", "Effect 'NOT THERE' not found"),
        # A controller that does not report its overlays: the list sent back
        # would take away the ones it has.
        ({"overlayEffects": None, "_drop": True}, "NEW YEAR", "does not report the snow"),
        (
            {"overlayEffects": [{"overlayType": "snow", "targetEffect": 1}]},
            "NEW YEAR",
            "does not report the snow",
        ),
        ({"switchState": 0}, "NEW YEAR", "Turn the light on before setting"),
        ({"_detail_stale": True}, "NEW YEAR", "may be out of date"),
    ],
)
async def test_set_overlays_refuses_what_it_cannot_set_safely(
    hass, mock_api, device, name, match
):
    """No such effect, overlays it cannot read whole, a light that is off, an old list."""
    device = dict(device)
    if device.pop("_drop", False):
        data = {
            key: value
            for key, value in MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID].items()
            if key != "overlayEffects"
        }
    else:
        data = {**MOCK_COORDINATOR_DATA[MOCK_DEVICE_ID], **device}
    await _setup_integration(
        hass, mock_api, coordinator_data={MOCK_DEVICE_ID: data},
        entry_id="test_entry_overlays_refused",
        unique_id="test_client_id_overlays_refused",
    )
    mock_api.reset_mock()

    with pytest.raises(ServiceValidationError, match=match):
        await _set_overlays(hass, name, snow=True)

    assert mock_api.mock_calls == []


async def test_set_overlays_a_null_list_counts_as_none(hass, mock_api, pauses, clock):
    """``null`` is how the API takes "no overlays", so it is read as an empty list."""
    await _setup_with_overlays(hass, mock_api, None, "overlays_null")
    _controller_takes_overlays(mock_api, pauses)
    pauses.clear()

    await _set_overlays(hass, "NEW YEAR", lightning=True)

    assert pauses == [*_READ_FIRST, ("overlays", [(_LIGHTNING, 1)]), *_LOOK]


async def test_set_overlays_looks_again_while_the_report_lags(
    hass, mock_api, pauses, clock
):
    """One report from before the overlays took settles nothing."""
    await _setup_with_overlays(hass, mock_api, [], "overlays_lag")
    _controller_takes_overlays(mock_api, pauses, slow=1)
    pauses.clear()

    await _set_overlays(hass, "NEW YEAR", snow=True)

    assert pauses == [*_READ_FIRST, ("overlays", [(_SNOW, 1)]), *_LOOK, *_LOOK]


async def test_set_overlays_the_controller_did_not_act_on_fails(
    hass, mock_api, pauses, clock
):
    """The cloud answers with success either way, so the report is what counts.

    Read since, the list Home Assistant has is the controller's own, so the
    overlays can be sent again at once.
    """
    await _setup_with_overlays(hass, mock_api, [], "overlays_deaf")
    _controller_takes_overlays(mock_api, pauses, acts=False)
    pauses.clear()

    with pytest.raises(HomeAssistantError, match="so it did not act on them"):
        await _set_overlays(hass, "NEW YEAR", snow=True)

    assert pauses == [*_READ_FIRST, ("overlays", [(_SNOW, 1)]), *(_LOOK * _DELETE_LOOKS)]
    patterns = await _get_patterns(hass)
    assert _overlays_of(patterns, "NEW YEAR") == (False, False)
    assert patterns["overlays_problem"] is None

    _controller_takes_overlays(mock_api, pauses)
    await _set_overlays(hass, "NEW YEAR", snow=True)
    assert _overlays_of(await _get_patterns(hass), "NEW YEAR") == (True, False)


async def test_set_overlays_refused_by_the_cloud_fails_at_once(
    hass, mock_api, pauses, clock
):
    """Overlays the cloud refuses reached no controller: there is nothing to look for."""
    await _setup_with_overlays(hass, mock_api, [], "overlays_refused")
    _controller_takes_overlays(
        mock_api, pauses, acts=False,
        answer=TrimlightApiError("API error 12999: Internal API error", code=12999),
    )
    pauses.clear()

    with pytest.raises(
        HomeAssistantError, match="Failed to set the snow and lightning of 'NEW YEAR'"
    ):
        await _set_overlays(hass, "NEW YEAR", snow=True)

    assert pauses == [*_READ_FIRST, ("overlays", [(_SNOW, 1)])]
    assert (await _get_patterns(hass))["overlays_problem"] is None


@pytest.mark.parametrize("acts", [True, False])
async def test_set_overlays_that_got_no_answer_is_settled_by_the_report(
    hass, mock_api, pauses, clock, acts
):
    """Sent once; what the report then shows says whether it took."""
    await _setup_with_overlays(hass, mock_api, [], f"overlays_quiet_{acts}")
    _controller_takes_overlays(
        mock_api, pauses, acts=acts, answer=TrimlightApiError("Request timed out")
    )
    pauses.clear()

    if acts:
        await _set_overlays(hass, "NEW YEAR", snow=True)
        assert pauses == [*_READ_FIRST, ("overlays", [(_SNOW, 1)]), *_LOOK]
    else:
        with pytest.raises(HomeAssistantError, match="Request timed out"):
            await _set_overlays(hass, "NEW YEAR", snow=True)
    mock_api.set_overlays.assert_awaited_once()


async def test_set_overlays_that_could_not_be_checked_holds_back_more(
    hass, mock_api, pauses, clock
):
    """With no report to see them in, the list is not sent again changed.

    Sent changed, it would carry what Home Assistant last read, which the
    overlays sent may already have replaced. A report the controller was
    asked for after them settles it.
    """
    coordinator = await _setup_with_overlays(hass, mock_api, [], "overlays_blind")
    await _poll(hass, coordinator, mock_api, switch_state=1, overlayEffects=[])
    _controller_takes_overlays(mock_api, pauses)
    sent = mock_api.set_overlays.side_effect

    async def set_overlays(device_id, overlays):
        await sent(device_id, overlays)
        # Polls are kept away while another light of the account comes on.
        coordinator.leave_alone("another_device", 600)

    mock_api.set_overlays.side_effect = set_overlays
    pauses.clear()

    with pytest.raises(HomeAssistantError, match="could not read the controller's report"):
        await _set_overlays(hass, "NEW YEAR", snow=True)

    # Each look's poll is kept away as well.
    assert pauses == [
        *_READ_FIRST,
        ("overlays", [(_SNOW, 1)]),
        *([("light", _DELETE_CLEARANCE)] * _DELETE_LOOKS),
    ]
    patterns = await _get_patterns(hass)
    not_known = "has not been able to read them back"
    assert not_known in patterns["overlays_problem"]
    assert patterns["problem"] is None
    with pytest.raises(ServiceValidationError, match=not_known):
        await _set_overlays(hass, "INDEPENDENCE DAY", lightning=True)
    mock_api.set_overlays.assert_awaited_once()

    coordinator.leave_alone("another_device", 0.0)
    clock.now += _DELETE_CLEARANCE
    await coordinator.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)

    patterns = await _get_patterns(hass)
    assert patterns["overlays_problem"] is None
    assert _overlays_of(patterns, "NEW YEAR") == (True, False)


async def test_set_overlays_whose_report_cannot_be_read_says_why(
    hass, mock_api, pauses, clock
):
    """A report that fails leaves the effects list in doubt as well, and says so."""
    coordinator = await _setup_with_overlays(hass, mock_api, [], "overlays_unread")
    _controller_takes_overlays(mock_api, pauses)
    sent = mock_api.set_overlays.side_effect

    async def set_overlays(device_id, overlays):
        await sent(device_id, overlays)
        mock_api.get_device.side_effect = TrimlightApiError("Request timed out")

    mock_api.set_overlays.side_effect = set_overlays

    with pytest.raises(HomeAssistantError, match="could not read the controller's report"):
        await _set_overlays(hass, "NEW YEAR", snow=True)

    patterns = await _get_patterns(hass)
    assert "has not been able to read them back" in patterns["overlays_problem"]
    assert "may be out of date" in patterns["problem"]

    mock_api.get_device.side_effect = None
    await _poll(
        hass, coordinator, mock_api, switch_state=1,
        overlayEffects=_overlay_list((_SNOW, 1)),
    )
    patterns = await _get_patterns(hass)
    assert patterns["overlays_problem"] is None
    assert patterns["problem"] is None


async def test_set_overlays_keeps_a_change_made_in_the_app_since_the_poll(
    hass, mock_api, pauses, clock
):
    """The list goes back as the controller has it now, not as the last poll had it.

    Lightning turned on for NEW YEAR in the Trimlight app after the poll is
    in the report read before the list is sent, so it stays on.
    """
    await _setup_with_overlays(hass, mock_api, [], "overlays_app")
    _controller_takes_overlays(mock_api, pauses)
    # Changed in the app: what the controller reports from now on.
    mock_api.get_device.return_value = {
        **mock_api.get_device.return_value,
        "overlayEffects": _overlay_list((_LIGHTNING, 1)),
    }
    pauses.clear()

    await _set_overlays(hass, "INDEPENDENCE DAY", snow=True)

    assert pauses == [
        *_READ_FIRST, ("overlays", [(_LIGHTNING, 1), (_SNOW, 2)]), *_LOOK
    ]
    patterns = await _get_patterns(hass)
    assert _overlays_of(patterns, "NEW YEAR") == (False, True)
    assert _overlays_of(patterns, "INDEPENDENCE DAY") == (True, False)


async def test_set_overlays_turned_off_in_the_app_since_the_poll_is_sent(
    hass, mock_api, pauses, clock
):
    """Snow the last poll showed, and the app has taken off since, goes on again."""
    await _setup_with_overlays(
        hass, mock_api, _overlay_list((_SNOW, 2)), "overlays_app_off"
    )
    _controller_takes_overlays(mock_api, pauses)
    mock_api.get_device.return_value = {
        **mock_api.get_device.return_value, "overlayEffects": []
    }
    pauses.clear()

    await _set_overlays(hass, "INDEPENDENCE DAY", snow=True)

    assert pauses == [*_READ_FIRST, ("overlays", [(_SNOW, 2)]), *_LOOK]
    assert _overlays_of(await _get_patterns(hass), "INDEPENDENCE DAY") == (True, False)


async def test_set_overlays_sends_nothing_when_the_report_cannot_be_read_first(
    hass, mock_api, pauses, clock
):
    """Without the controller's list as it is now, nothing goes back changed."""
    coordinator = await _setup_with_overlays(hass, mock_api, [], "overlays_unread_first")
    _controller_takes_overlays(mock_api, pauses)
    coordinator.leave_alone("another_device", 600)
    pauses.clear()

    with pytest.raises(
        HomeAssistantError, match="so nothing was sent for 'NEW YEAR'"
    ):
        await _set_overlays(hass, "NEW YEAR", snow=True)

    # Read as often as a list is looked at for a delete, then given up on.
    assert pauses == [("light", _DELETE_CLEARANCE)] * (_DELETE_LOOKS - 1)
    mock_api.set_overlays.assert_not_awaited()
    assert (await _get_patterns(hass))["overlays_problem"] is None


async def test_set_overlays_on_a_pattern_saved_a_moment_ago_waits_for_the_list(
    hass, mock_api, pauses, clock
):
    """The overlays go to the controller by the effect's id, read from its list first.

    A pattern saved moments ago is known from Home Assistant's own record
    alone, as for a delete. Once the list has it, the overlays go to the id
    the save came back with.
    """
    await _setup_with_overlays(hass, mock_api, [], "overlays_fresh")
    _note_commands(mock_api, pauses)
    _controller_takes_deletes(mock_api)
    await _save_pattern(hass, **_GAME_DAY)
    _controller_lists_after(
        mock_api, _stored(99, "Game Day", _OWN_PATTERN_SENT), reports=0
    )
    _controller_takes_overlays(mock_api, pauses)
    pauses.clear()

    await _set_overlays(hass, "Game Day", snow=True, lightning=True)

    assert pauses == [
        ("light", _DELETE_CLEARANCE),
        ("poll", SHADOW_SETTLE),
        ("overlays", [(_SNOW, 99), (_LIGHTNING, 99)]),
        *_LOOK,
    ]
    assert _overlays_of(await _get_patterns(hass), "Game Day") == (True, True)


async def test_effect_with_its_overlays_turned_off_can_be_deleted(
    hass, mock_api, pauses, clock
):
    """Turning off an effect's snow and lightning frees it to be deleted."""
    await _setup_with_overlays(
        hass, mock_api, _overlay_list((_SNOW, 2), (_LIGHTNING, 1)), "overlays_delete"
    )
    _controller_takes_deletes(mock_api, pauses)
    _controller_takes_overlays(mock_api, pauses)
    pauses.clear()

    await _set_overlays(hass, "INDEPENDENCE DAY", snow=False)
    await _delete_pattern(hass, "INDEPENDENCE DAY")

    assert pauses == [
        *_READ_FIRST, ("overlays", [(_LIGHTNING, 1)]), *_LOOK,
        ("delete", 2), *_LOOK,
    ]
    assert _effect_list(hass) == ["NEW YEAR"]


# --------------------------------------------------------------------------- #
# Backup and restore                                                            #
# --------------------------------------------------------------------------- #

_HELD = {"backupKey": "key-1", "backupTime": "2026-11-01 09:30:00 EST"}


def _cloud_keeps_backups(mock_api, timeline=None, *, held=_HELD, makes=True, answer=None):
    """Have the mocked cloud hold ``held``, and a new backup once it is sent one.

    Without ``makes`` it keeps holding the old one; ``answer`` is an error to
    answer the backup with. Each backup is noted in ``timeline`` by its label.
    """
    holding = {"backup": held}

    async def create_backup(device_id, label):
        if timeline is not None:
            timeline.append(("backup", label))
        if makes:
            holding["backup"] = {"backupKey": "key-2", "backupTime": label}
        if answer is not None:
            raise answer

    async def get_backup(device_id):
        return holding["backup"]

    mock_api.create_backup.side_effect = create_backup
    mock_api.get_backup.side_effect = get_backup
    return holding


async def _create_backup(hass):
    await hass.services.async_call(
        DOMAIN, SERVICE_CREATE_BACKUP, {"entity_id": _entity_id()}, blocking=True
    )


async def _restore_backup(hass):
    await hass.services.async_call(
        DOMAIN, SERVICE_RESTORE_BACKUP, {"entity_id": _entity_id()}, blocking=True
    )


async def _get_backup(hass):
    response = await hass.services.async_call(
        DOMAIN, SERVICE_GET_BACKUP, {"entity_id": _entity_id()},
        blocking=True, return_response=True,
    )
    return response[_entity_id()]


_LABEL = re.compile(
    r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} (HST|HDT|AKST|AKDT|PST|PDT|MST|MDT|CST|CDT|EST|EDT)"
)


async def test_create_backup_labels_it_and_sees_the_cloud_hold_it(
    hass, mock_api, pauses, clock
):
    """The backup is labelled with the time, as the API takes it, and looked for.

    Sent the way a delete is, on its own, and the call returns once the
    cloud holds a backup with that label.
    """
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_backup", unique_id="test_client_id_backup",
    )
    _cloud_keeps_backups(mock_api, pauses)
    pauses.clear()

    await _create_backup(hass)

    ((step, label), *looks) = pauses
    assert step == "backup"
    assert _LABEL.fullmatch(label)
    assert looks == [("light", _BACKUP_SETTLE)]
    assert mock_api.get_backup.await_count == 2  # Before, and the first look.
    mock_api.set_switch_state.assert_not_awaited()
    backup = await _get_backup(hass)
    assert backup["backed_up"] is True
    assert backup["label"] == label


async def test_create_backup_gets_eastern_time_outside_the_event_loop(
    hass, mock_api, pauses, clock
):
    """Outside the US, the label is in Eastern time, got without blocking the loop.

    Getting a time zone can read the time zone database from disk, which Home
    Assistant asks integrations not to do in the event loop.
    """
    await hass.config.async_set_time_zone("Europe/London")
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_backup", unique_id="test_client_id_backup",
    )
    _cloud_keeps_backups(mock_api, pauses)
    pauses.clear()
    get_time_zone = dt_util.get_time_zone
    in_the_loop = []

    def watched(name):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass  # A worker thread, where reading from disk is fine.
        else:
            in_the_loop.append(name)
        return get_time_zone(name)

    with patch.object(dt_util, "get_time_zone", watched):
        await _create_backup(hass)

    assert in_the_loop == []
    ((step, label), *_looks) = pauses
    assert step == "backup"
    assert label.endswith((" EST", " EDT"))


async def test_create_backup_counts_a_backup_the_cloud_labels_its_own_way(
    hass, mock_api, pauses, clock
):
    """A backup that is not the one held before is the new one, however it is labelled."""
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_backup_own", unique_id="test_client_id_backup_own",
    )
    holding = _cloud_keeps_backups(mock_api, pauses, makes=False)

    async def create_backup(device_id, label):
        pauses.append(("backup", label))
        holding["backup"] = {"backupKey": "key-1", "backupTime": "19/12/2026 10:00"}

    mock_api.create_backup.side_effect = create_backup
    pauses.clear()

    await _create_backup(hass)

    assert pauses[1:] == [("light", _BACKUP_SETTLE)]


async def test_create_backup_the_cloud_does_not_hold_fails(hass, mock_api, pauses, clock):
    """Still holding the old backup after the last look, the cloud did not make one."""
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_backup_none", unique_id="test_client_id_backup_none",
    )
    _cloud_keeps_backups(mock_api, pauses, makes=False)
    pauses.clear()

    with pytest.raises(HomeAssistantError, match="but does not hold it"):
        await _create_backup(hass)

    assert pauses[1:] == [("light", _BACKUP_SETTLE)] * _BACKUP_LOOKS


async def test_create_backup_refused_by_the_cloud_fails_at_once(
    hass, mock_api, pauses, clock
):
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_backup_refused", unique_id="test_client_id_backup_refused",
    )
    _cloud_keeps_backups(
        mock_api, pauses, makes=False,
        answer=TrimlightApiError("API error 12999: Internal API error", code=12999),
    )
    pauses.clear()

    with pytest.raises(HomeAssistantError, match=r"Failed to back up .*12999"):
        await _create_backup(hass)

    assert len(pauses) == 1


@pytest.mark.parametrize("makes", [True, False])
async def test_create_backup_that_got_no_answer_is_settled_by_what_the_cloud_holds(
    hass, mock_api, pauses, clock, makes
):
    await _setup_integration(
        hass, mock_api,
        entry_id=f"test_entry_backup_quiet_{makes}",
        unique_id=f"test_client_id_backup_quiet_{makes}",
    )
    _cloud_keeps_backups(
        mock_api, pauses, makes=makes, answer=TrimlightApiError("Request timed out")
    )

    if makes:
        await _create_backup(hass)
    else:
        with pytest.raises(HomeAssistantError, match=r"Failed to back up .*timed out"):
            await _create_backup(hass)
    mock_api.create_backup.assert_awaited_once()


async def test_create_backup_needs_to_read_the_backup_held_before(
    hass, mock_api, pauses, clock
):
    """Without the backup held before, a new one could not be told apart: nothing is sent."""
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_backup_unread", unique_id="test_client_id_backup_unread",
    )
    mock_api.get_backup.side_effect = TrimlightApiError("Request timed out")

    with pytest.raises(HomeAssistantError, match="before making a new one"):
        await _create_backup(hass)

    mock_api.create_backup.assert_not_awaited()


async def test_create_backup_that_cannot_be_read_back_says_so(
    hass, mock_api, pauses, clock
):
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_backup_blind", unique_id="test_client_id_backup_blind",
    )
    _cloud_keeps_backups(mock_api, pauses)
    reads = [_HELD]

    async def get_backup(device_id):
        if reads:
            return reads.pop()
        raise TrimlightApiError("Request timed out")

    mock_api.get_backup.side_effect = get_backup

    with pytest.raises(HomeAssistantError, match="could not read what Trimlight's cloud"):
        await _create_backup(hass)


@pytest.mark.parametrize("action", [_create_backup, _restore_backup])
async def test_backup_and_restore_need_the_light_on(hass, mock_api, action):
    """A controller that is off does not act on a command on its own."""
    await _setup_integration(
        hass, mock_api, coordinator_data=_off(),
        entry_id="test_entry_backup_off", unique_id="test_client_id_backup_off",
    )
    mock_api.reset_mock()

    with pytest.raises(ServiceValidationError, match="Turn the light on before"):
        await action(hass)

    assert mock_api.mock_calls == []


_RESTORED = [
    {**MOCK_DEVICE_DETAIL["effects"][1], "id": 1},
    {**MOCK_DEVICE_DETAIL["effects"][0], "id": 2, "name": "OLD FAVOURITE"},
]


def _controller_takes_restores(mock_api, timeline=None, *, acts=True, answer=None):
    """Have the mocked controller list the backup's effects once it is restored."""
    inner = mock_api.get_device.side_effect
    restored = {"done": False}

    async def restore_backup(device_id, key):
        if timeline is not None:
            timeline.append(("restore", key))
        if acts:
            restored["done"] = True
        if answer is not None:
            raise answer

    async def get_device(device_id):
        if inner is not None:
            detail = await inner(device_id)
        else:
            detail = mock_api.get_device.return_value
        if restored["done"]:
            return {**detail, "effects": _RESTORED}
        return detail

    mock_api.restore_backup.side_effect = restore_backup
    mock_api.get_device.side_effect = get_device


_RESTORE_LOOK = [("light", _RESTORE_SETTLE), ("poll", SHADOW_SETTLE)]


async def test_restore_backup_restores_it_and_reads_the_list_again(
    hass, mock_api, pauses, clock
):
    """The backup the cloud holds is restored, and the effects read again after.

    What Home Assistant knew of the effects goes: the pattern it saved, and
    the effect it showed, whose id may now be another effect's.
    """
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_restore", unique_id="test_client_id_restore",
    )
    _cloud_keeps_backups(mock_api)
    _note_commands(mock_api, pauses)
    await _save_pattern(hass, **_GAME_DAY)
    _controller_takes_restores(mock_api, pauses)
    clock.now += _COMMAND_COOLDOWN + 1
    pauses.clear()

    await _restore_backup(hass)

    assert pauses == [("restore", "key-1"), *_RESTORE_LOOK]
    mock_api.restore_backup.assert_awaited_once_with(MOCK_DEVICE_ID, "key-1")
    assert _effect_list(hass) == ["INDEPENDENCE DAY", "OLD FAVOURITE"]
    entity = _entity(hass)
    assert entity._own_patterns == {}
    assert entity._color_effect_id is None
    assert entity._unverified_restore is None
    patterns = await _get_patterns(hass)
    assert patterns["problem"] is None
    assert [p["name"] for p in patterns["patterns"]] == [
        "INDEPENDENCE DAY", "OLD FAVOURITE",
    ]


async def test_restore_without_a_backup_is_refused(hass, mock_api):
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_restore_none", unique_id="test_client_id_restore_none",
    )
    _cloud_keeps_backups(mock_api, held=None)

    with pytest.raises(ServiceValidationError, match="holds no backup"):
        await _restore_backup(hass)

    mock_api.restore_backup.assert_not_awaited()


async def test_restore_whose_backup_cannot_be_read_sends_nothing(hass, mock_api):
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_restore_unread", unique_id="test_client_id_restore_unread",
    )
    mock_api.get_backup.side_effect = TrimlightApiError("Request timed out")

    with pytest.raises(HomeAssistantError, match="Could not read the backup"):
        await _restore_backup(hass)

    mock_api.restore_backup.assert_not_awaited()


async def test_restore_refused_by_the_cloud_changes_nothing(
    hass, mock_api, pauses, clock
):
    """A restore the cloud refuses reached no controller: what HA knew still stands."""
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_restore_refused",
        unique_id="test_client_id_restore_refused",
    )
    _cloud_keeps_backups(mock_api)
    _controller_takes_restores(
        mock_api, pauses, acts=False,
        answer=TrimlightApiError("API error 12999: Internal API error", code=12999),
    )
    pauses.clear()

    with pytest.raises(HomeAssistantError, match=r"Failed to restore the backup .*12999"):
        await _restore_backup(hass)

    assert pauses == [("restore", "key-1")]
    assert _entity(hass)._unverified_restore is None
    assert (await _get_patterns(hass))["problem"] is None


async def test_restore_that_could_not_be_read_afterwards_holds_back_saves(
    hass, mock_api, pauses, clock
):
    """Every effect may have another id after a restore, so nothing is saved blind.

    Not a pattern, nor a brightness or a colour, which are saved into an
    effect by its id. A list the controller was asked for long enough after
    the restore settles it.
    """
    coordinator = await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_restore_blind", unique_id="test_client_id_restore_blind",
    )
    _cloud_keeps_backups(mock_api)
    _controller_takes_restores(mock_api, pauses)
    mock_api.get_device.side_effect = TrimlightApiError("Request timed out")
    pauses.clear()

    with pytest.raises(HomeAssistantError, match="could not read the controller's effects"):
        await _restore_backup(hass)

    assert pauses == [
        ("restore", "key-1"),
        *_RESTORE_LOOK,
        *([("light", _DELETE_CLEARANCE), ("poll", SHADOW_SETTLE)] * (_DELETE_LOOKS - 1)),
    ]
    not_known = "restored this controller's backup moments ago"
    assert not_known in (await _get_patterns(hass))["problem"]
    with pytest.raises(ServiceValidationError, match=not_known):
        await _save_pattern(hass, **_GAME_DAY)
    with pytest.raises(ServiceValidationError, match=not_known):
        await _turn_on(hass, **{ATTR_BRIGHTNESS: 120})
    with pytest.raises(ServiceValidationError, match=not_known):
        await _set_overlays(hass, "NEW YEAR", snow=True)
    mock_api.save_effect.assert_not_awaited()

    mock_api.get_device.side_effect = None
    await _poll(hass, coordinator, mock_api, switch_state=1, effects=_RESTORED)

    assert (await _get_patterns(hass))["problem"] is None
    assert _effect_list(hass) == ["INDEPENDENCE DAY", "OLD FAVOURITE"]


async def test_restore_that_got_no_answer_says_it_may_not_have_been_carried_out(
    hass, mock_api, pauses, clock
):
    """The list is read all the same, and the call says the restore is in doubt."""
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_restore_quiet", unique_id="test_client_id_restore_quiet",
    )
    _cloud_keeps_backups(mock_api)
    _controller_takes_restores(
        mock_api, pauses, acts=False, answer=TrimlightApiError("Request timed out")
    )

    with pytest.raises(HomeAssistantError, match="may not have been carried out"):
        await _restore_backup(hass)

    mock_api.restore_backup.assert_awaited_once()
    assert (await _get_patterns(hass))["problem"] is None
    assert _effect_list(hass) == ["NEW YEAR", "INDEPENDENCE DAY"]


@pytest.mark.parametrize(
    ("held", "expected"),
    [
        (
            {"backupKey": "abc", "backupTime": "2026-12-19 18:30:05 EST"},
            {
                "backed_up": True,
                "time": "2026-12-19T18:30:05-05:00",
                "label": "2026-12-19 18:30:05 EST",
            },
        ),
        # One the Trimlight app labelled some other way.
        (
            {"backupKey": "abc", "backupTime": "19/12/2026 6:30 PM"},
            {"backed_up": True, "time": None, "label": "19/12/2026 6:30 PM"},
        ),
        ({"backupKey": "abc"}, {"backed_up": True, "time": None, "label": None}),
        (None, {"backed_up": False, "time": None, "label": None}),
        ({"backupKey": "", "backupTime": None}, {"backed_up": False, "time": None, "label": None}),
    ],
)
async def test_get_backup_describes_the_backup_the_cloud_holds(
    hass, mock_api, held, expected
):
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_get_backup", unique_id="test_client_id_get_backup",
    )
    mock_api.get_backup.return_value = held

    assert await _get_backup(hass) == expected
    mock_api.get_backup.assert_awaited_once_with(MOCK_DEVICE_ID)


async def test_get_backup_says_when_the_cloud_cannot_be_read(hass, mock_api):
    await _setup_integration(
        hass, mock_api,
        entry_id="test_entry_get_backup_err", unique_id="test_client_id_get_backup_err",
    )
    mock_api.get_backup.side_effect = TrimlightApiError("Request timed out")

    with pytest.raises(HomeAssistantError, match="Could not read the backup"):
        await _get_backup(hass)
