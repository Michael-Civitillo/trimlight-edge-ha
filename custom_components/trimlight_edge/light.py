"""Trimlight Edge light platform."""

from __future__ import annotations

import asyncio
import colorsys
import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple

import voluptuous as vol

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_EFFECT,
    ATTR_HS_COLOR,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.core import HomeAssistant, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import (
    AddEntitiesCallback,
    async_get_current_platform,
)
from homeassistant.helpers.restore_state import (
    ExtraStoredData,
    RestoredExtraData,
    RestoreEntity,
)
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .api import TrimlightApiError, TrimlightAuthError, mask_id
from .controller_backup import (
    FALLBACK_TIME_ZONE,
    backup_label,
    backup_time,
    same_backup_time,
)
from .const import (
    ATTR_LIGHTNING,
    ATTR_NAME,
    ATTR_SNOW,
    COMBINED_EFFECT_ID,
    DOMAIN,
    EFFECT_CATEGORY_BUILTIN,
    EFFECT_CATEGORY_CUSTOM,
    EFFECT_MODE_STATIC,
    HA_COLOR_EFFECT_NAME,
    PATTERN_MAX_SAVED,
    PATTERN_NAME_MAX_LENGTH,
    SCHEDULE_REPETITION_EVERYDAY,
    SCHEDULE_REPETITION_TODAY,
    SCHEDULE_REPETITION_WEEKDAYS,
    SCHEDULE_REPETITION_WEEKEND,
    SERVICE_CREATE_BACKUP,
    SERVICE_DELETE_PATTERN,
    SERVICE_GET_BACKUP,
    SERVICE_GET_PATTERNS,
    SERVICE_RESTORE_BACKUP,
    SERVICE_SAVE_PATTERN,
    SERVICE_SET_OVERLAYS,
    SERVICE_SHOW_PATTERN,
    SWITCH_STATE_MANUAL,
    SWITCH_STATE_OFF,
    SWITCH_STATE_TIMER,
)
from .coordinator import TrimlightCoordinator
from .overlay import overlays_on, read_overlays, with_overlays
from .pattern import (
    DELETE_PATTERN_SCHEMA,
    SAVE_PATTERN_SCHEMA,
    SET_OVERLAYS_SCHEMA,
    SHOW_PATTERN_SCHEMA,
    as_saved,
    build_pattern,
    describe_effect,
    name_key,
    pattern_name,
)

if TYPE_CHECKING:
    from . import TrimlightConfigEntry

_LOGGER = logging.getLogger(__name__)

# All commands go through the API client's shared lock anyway; run entity
# updates one at a time so commands don't pile up behind each other. Not
# relied on to keep the account's lights from sending commands at the same
# time: the coordinator's ``command_lock`` does that.
PARALLEL_UPDATES = 1

# Seconds to hold optimistic state after a command before trusting API state.
_COMMAND_COOLDOWN = 60

# How a controller that is off takes commands. Every poll starts by asking the
# controller to report (notify-update-shadow), and on the one measured, over
# an eight-hour run of scripts/trimlight_lab.py (firmware 1.17.75), that
# request changes what a controller that is off does with what it is sent
# next:
#
#   - for the first seconds after it, commands are lost. A power-on sent 2 s
#     after the request did nothing in 41 of 41 tries;
#   - after that the next command, whichever it is, is lost too. A power-on on
#     its own lit nothing in 18 of 18 tries;
#   - the command after that one is acted on, and the controller then takes no
#     other for a few seconds. A second command 0.6 s behind it was dropped in
#     22 of 22 tries, and 3 s behind it in 2 of 2; from 5 s on it was acted on
#     in 11 of 11.
#
# So "power on, show the effect" lit the strip in 38 of 38 tries, and "power
# on, save the brightness, show the effect", which is how a turn-on with a
# brightness or a colour used to be sent, in 0 of 13: the save took the one
# place, the strip was never told to show anything, and the power-on had been
# lost. The same commands with the save and its effect command held back until
# the controller had come on worked in 5 of 5.
#
# A controller that is on showed none of this. Nor did one that had not been
# asked to report since it was switched off: of four tries on one, the two
# that could tell the difference had it act on every command at once.
#
# Seconds to leave between a request for a report and a turn-on from off: the
# distance the 38 turn-ons that worked had from theirs.
_REPORT_CLEARANCE = 9.0
# How many times a turn-on looks whether it is that far from one, waiting in
# between, before it goes ahead regardless.
_CLEARANCE_LOOKS = 6
# Seconds to give a controller that is coming on from off before sending it
# anything else. The tries that worked left 5 s; this allows some more.
_WAKE_SETTLE = 7.0
# Seconds after the last command of a turn-on from off during which the
# controller is not polled. A request for a report sent between the power-on
# and the effect command left the strip dark; the turn-ons that worked had
# none until 3 s after their last command.
_QUIET_AFTER_TURN_ON = 3.5
# The longest a turn-on may keep the poll away, however long it takes.
_QUIET_LIMIT = 60.0
# Seconds after a turn-on's last command from which a report says whether it
# took. One asked for 3 s after a turn-on that worked still said "off"; asked
# for 8 s after it, it said "on" every time.
_CONFIRM_AFTER = 10.0

# A pattern played through the preview endpoint, which is what the
# show_pattern action sends, has a rule of its own. Measured on the same
# controller with scripts/trimlight_preview_probe.py: one that is on showed
# every pattern it was sent, at once. One that is off never did. "Power on,
# the pattern" left the strip dark in 3 of 3 tries, with the pattern in the
# controller's report as its current effect, and the same two commands sent
# again 7 s later did not light it either (0 of 3). Brought on first the way
# a plain turn-on does it, and sent the pattern once it had come on ("power
# on, show an effect, 7 s, power on, the pattern"), it showed the pattern in
# 3 of 3 tries; with a second power-on in the effect's place, in 2 of 2. So a
# pattern is only ever sent to a strip that has been brought on.
#
# The controller was in manual mode, or off, for all of that. On its timer
# with the lights dark by its schedule, it took a pattern as its current
# effect and stayed dark, still on its timer (2 of 2), and lit when it was
# brought on as from off. On its timer with the lights lit it was not tried,
# so a pattern for a light its timer has lit goes out as to one that is off.
#
# The key a turn-on finds its pattern under. Not a light.turn_on parameter:
# only the show_pattern action puts one there.
_ATTR_PATTERN = "pattern"

# A pattern that is to be saved under a name, which is what the save_pattern
# action sends, was not measured as such. It is sent the way that follows
# from what was:
#
#   - a controller that is on did everything it was sent, saves included,
#     which is why the lab's own tidy-up brings the controller on before it
#     changes anything. "Power on, save, show the effect" is how a colour has
#     been set on a light that is on all along;
#   - a controller that is off stores a save that is the one command it acts
#     on and stays dark (the 0 of 13 above), and loses one that is the first
#     thing it is sent after a request to report ("save, power on": lost,
#     with the cloud answering success and an id for it all the same).
#
# So a save goes only to a strip that has been brought on, the way a pattern
# does, with the command that shows the saved effect straight behind it.
#
# The key a turn-on finds a pattern to save under, as for ``_ATTR_PATTERN``.
_ATTR_SAVE = "save"

# How an effect is deleted, which is what the delete_pattern action does. The
# only deletes measured are the lab's own tidying up, and a delete here goes
# the way those went: to a controller that is on, five seconds behind the
# command before it, and then looked for in the controller's effect list,
# five seconds on and again after that, before anything else is sent. No
# request to report in those five seconds either, so the poll is kept away
# for them. On the lab's first long run, two deletes 1.3 s apart were both
# answered with success and only the first was carried out, with nothing but
# the list to say so.
#
# The look at the list is also what makes the next command safe. Whether the
# ids of the other effects stay as they were once one of them is gone is
# nothing the API documents or the lab measured, and an effect is changed and
# deleted by its id. So the list is read afresh, ids and all, before anything
# else is sent, and while that could not be done nothing saved on the
# controller is changed (see ``_unverified_delete``).
#
# Seconds from the command before a delete to the delete, and from the delete
# to each look at the list.
_DELETE_CLEARANCE = 5.0
# How many times the list is looked at for a delete to show in it. The lab
# gave one sixteen seconds.
_DELETE_LOOKS = 3

# How snow and lightning are set on a saved effect, which is what the
# set_overlays action does, and how a backup is made and put back, which is
# what create_backup and restore_backup do. None of them was measured. Each
# changes what the controller keeps, not what the strip shows, so each goes
# the way a delete does: on its own, to a controller that is on, five seconds
# behind the command before it, with the poll kept away until it has been
# looked for. Overlays are looked for in the controller's report, as a delete
# is in its list, and a backup in what the cloud holds.
#
# A restore puts back the controller's whole list of effects, ids and all, so
# nothing Home Assistant knew of them stands after it, and nothing is saved on
# the controller until its list has been read again (see
# ``_unverified_restore``). It is given longer than a delete before the first
# look, since it changes everything at once rather than one effect.
#
# Seconds from a backup to each look at what the cloud holds, and how many
# looks.
_BACKUP_SETTLE = 3.0
_BACKUP_LOOKS = 4
# Seconds from a restore to the first look at the controller's list. Looks
# after that are ``_DELETE_CLEARANCE`` apart, ``_DELETE_LOOKS`` in all.
_RESTORE_SETTLE = 10.0

# Maximum pixel entries in a custom effect (API docs: index range [0, 29]).
_MAX_PIXEL_ENTRIES = 30

# Effect fields the effect/save endpoint takes, as the device reports them in
# its effects list. A built-in effect is described by ``pixelLen``/``reverse``
# and a custom effect by its ``pixels`` array; each kind carries only its own
# set, so forwarding whichever keys are present re-saves either faithfully.
# ``category`` is deliberately not forwarded as reported: see
# ``_effect_category``.
_EFFECT_SAVE_KEYS = (
    "id",
    "name",
    "mode",
    "speed",
    "pixelLen",
    "reverse",
    "pixels",
)


def _effect_category(effect: dict[str, Any]) -> int | None:
    """Return the category to send when re-saving an effect from the device.

    The effect/save endpoint accepts only ``EFFECT_CATEGORY_BUILTIN`` and
    ``EFFECT_CATEGORY_CUSTOM`` (error 12008 otherwise), but the ``category``
    the device reports in its effects list hasn't always matched: custom
    effects have been seen reported as 2, the numbering the API docs' own
    examples use. The kind of effect is unambiguous from its shape — per the
    docs (section 4.2) a built-in effect carries ``pixelLen``/``reverse`` and
    a custom one its ``pixels`` array — so derive it from that, and only echo
    the reported value when the shape doesn't settle it.
    """
    has_pixels = bool(effect.get("pixels"))
    has_pixel_len = effect.get("pixelLen") is not None
    if has_pixels and not has_pixel_len:
        return EFFECT_CATEGORY_CUSTOM
    if has_pixel_len and not has_pixels:
        return EFFECT_CATEGORY_BUILTIN
    return effect.get("category")


def _fit_for_a_new_effect(name: str) -> bool:
    """Whether a pattern can be saved as a new effect under ``name`` as it is.

    That is a name ``pattern.pattern_name`` takes and gives back unchanged.
    One that only saves over the effect that has it, to the letter, is not.
    """
    try:
        return pattern_name(name) == name
    except vol.Invalid:
        return False


def _backup_key(held: dict[str, Any] | None) -> Any:
    """Return the key of the backup the cloud holds, or None if it holds none.

    The API documents it as a string; a number is taken as well, and handed
    back to the restore as it came.
    """
    key = (held or {}).get("backupKey")
    if isinstance(key, bool) or not isinstance(key, (str, int)) or key == "":
        return None
    return key


def _backup_label_of(held: dict[str, Any] | None) -> Any:
    """Return the time a backup the cloud holds is labelled with, as it came."""
    return (held or {}).get("backupTime")


def _backup_marks(held: dict[str, Any] | None) -> tuple[Any, Any]:
    """Return what tells one backup from another: its key and its label."""
    return _backup_key(held), _backup_label_of(held)


def _hs_to_api_color(hs: tuple[float, float]) -> int:
    """Convert HA hs_color (hue 0-360, sat 0-100) to API decimal RGB integer."""
    h, s = hs
    r, g, b = colorsys.hsv_to_rgb(h / 360.0, s / 100.0, 1.0)
    return (round(r * 255) << 16) | (round(g * 255) << 8) | round(b * 255)


def _is_number(value: Any) -> bool:
    """Return True for a real number, which a JSON boolean is not."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


class _OwnSave(NamedTuple):
    """An effect as Home Assistant itself last saved it to the controller."""

    brightness: int
    saved_at: float  # time.monotonic()


class _PatternToSave(NamedTuple):
    """What the save_pattern action asked for."""

    name: str
    pattern: dict[str, Any]  # as build_pattern returns it


class _OwnPattern(NamedTuple):
    """An effect Home Assistant itself saved on a controller as a pattern."""

    name: str
    effect: dict[str, Any]  # as it was saved, under the id it was given
    saved_at: float  # time.monotonic()


class _SentDelete(NamedTuple):
    """A delete Home Assistant sent and could not see carried out."""

    name: str
    effect_id: Any
    sent_at: float  # time.monotonic()


class _SentOverlays(NamedTuple):
    """Overlays Home Assistant sent and could not see carried out."""

    name: str
    effect_id: Any
    sent_at: float  # time.monotonic()


class _SentTurnOn(NamedTuple):
    """A turn-on Home Assistant has sent and not yet seen the controller take."""

    kwargs: dict[str, Any]
    sent_at: float  # time.monotonic() of its last command
    again: bool  # whether it was already the second try


async def _pause(seconds: float) -> None:
    """Wait. A function of its own so that tests can stand in for the clock."""
    await asyncio.sleep(seconds)


def _api_color_to_hs(color: int) -> tuple[float, float]:
    """Convert an API decimal RGB integer back to HA hs_color.

    The inverse of ``_hs_to_api_color``. The device reports the pattern it is
    actually running on ``currentEffect.pixels``, so this is what lets HA show
    the colour on the strip rather than the last one it happened to send.
    """
    r = ((color >> 16) & 0xFF) / 255.0
    g = ((color >> 8) & 0xFF) / 255.0
    b = (color & 0xFF) / 255.0
    h, s, _ = colorsys.rgb_to_hsv(r, g, b)
    return (round(h * 360.0, 3), round(s * 100.0, 3))


def _running_color(current: dict[str, Any]) -> int | None:
    """Return the solid colour ``currentEffect`` is running, if it is one.

    Only a pattern with a single lit entry is a solid colour; anything else is
    a multi-colour effect whose first pixel would be misleading as "the"
    colour.
    """
    pixels = current.get("pixels")
    if not isinstance(pixels, list) or not pixels:
        return None
    lit = [
        p for p in pixels
        if isinstance(p, dict) and isinstance(p.get("count"), int) and p["count"] > 0
    ]
    if len(lit) != 1:
        return None
    color = lit[0].get("color")
    return color if isinstance(color, int) else None


def _effect_signature(effect: dict[str, Any]) -> tuple:
    """Identify an effect by its content, ignoring id, name and brightness."""
    pixels = effect.get("pixels")
    return (
        _effect_category(effect),
        effect.get("mode"),
        effect.get("speed"),
        repr(pixels) if pixels else None,
        effect.get("pixelLen"),
        effect.get("reverse"),
    )


def _match_running_effect(
    current: dict[str, Any], effects: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Return the saved effect ``currentEffect`` is running, if unambiguous.

    Controllers have been seen reporting no ``id`` on ``currentEffect`` while
    still reporting the pattern itself, so the running effect can be matched
    by content. A tie means two saved effects are identical apart from their
    name, and guessing between them would be worse than not knowing.
    """
    if not effects:
        return None
    if current.get("id") is not None:
        by_id = [e for e in effects if e.get("id") == current["id"]]
        if len(by_id) == 1:
            return by_id[0]
    wanted = _effect_signature(current)
    matches = [e for e in effects if _effect_signature(e) == wanted]
    return matches[0] if len(matches) == 1 else None


def _time_to_minutes(obj: Any) -> int | None:
    """Convert a schedule time object to minutes-since-midnight.

    Trimlight time objects use the same shape as the API ``currentDate``
    helper (``hours``/``minutes``). Older/alternate payloads may use
    ``hour``/``minute``; both are accepted.

    The API documents the ranges as hours [1, 24] and minutes [1, 60], so a
    schedule ending at ``24:00`` means midnight, not a broken value. Treating
    it as out of range threw the whole window away, which left Home Assistant
    reporting the light on for the entire day whenever a timer ended at
    midnight. A carried ``23:60`` means the same instant and is read the same
    way. Returns None for missing or genuinely out-of-range values so the
    caller can fall back to mode-based state instead of treating garbage as a
    real window.
    """
    if not isinstance(obj, dict):
        return None
    hours = obj.get("hours", obj.get("hour"))
    minutes = obj.get("minutes", obj.get("minute"))
    if hours is None or minutes is None:
        return None
    try:
        hours = int(hours)
        minutes = int(minutes)
    except (TypeError, ValueError):
        return None
    if not (0 <= hours <= 24 and 0 <= minutes <= 60):
        return None
    total = hours * 60 + minutes
    if total == 24 * 60:
        # Midnight at the end of the day. Expressed as minutes-since-midnight
        # it is 0, which makes a window like 18:00 -> 24:00 read as wrapping
        # to the next day, so it stays lit from 18:00 until midnight.
        return 0
    if total > 24 * 60:
        return None
    return total


def _now_in_window(now_minutes: int, start: int, end: int) -> bool:
    """Return True if now falls inside the [start, end) on-window.

    Handles windows that wrap past midnight (e.g. 18:00 -> 02:00).
    """
    # Zero-length windows are normally filtered out by ``_window_minutes``
    # before this is reached; this guard only matters for direct callers/tests.
    if start == end:
        return False
    if start < end:
        return start <= now_minutes < end
    # Wraps midnight: on from start until end the next day.
    return now_minutes >= start or now_minutes < end


def _window_minutes(entry: dict[str, Any]) -> tuple[int, int] | None:
    """Return an entry's (start, end) on-window in minutes, or None.

    A zero-length window (start == end) is ambiguous — it could mean "off" or
    an all-day "on" sentinel — so it's treated as no usable window. The caller
    then falls back to the on-state rather than risk reporting an on light as
    off.
    """
    start = _time_to_minutes(entry.get("startTime"))
    end = _time_to_minutes(entry.get("endTime"))
    if start is None or end is None or start == end:
        return None
    return start, end


def _daily_applies_today(entry: dict[str, Any], now: datetime) -> bool:
    """Return True if a daily schedule's repetition includes today.

    Only the day sets we can identify positively (week days / weekend) are
    excluded; "everyday", "today only", and any unrecognised repetition value
    are treated as applying so we never report an on light as off.
    """
    repetition = entry.get("repetition")
    is_weekend = now.weekday() >= 5  # Mon=0 … Sun=6
    if repetition == SCHEDULE_REPETITION_WEEKDAYS:
        return not is_weekend
    if repetition == SCHEDULE_REPETITION_WEEKEND:
        return is_weekend
    if repetition in (SCHEDULE_REPETITION_EVERYDAY, SCHEDULE_REPETITION_TODAY):
        return True
    return True  # Unrecognised repetition: assume it applies.


def _calendar_active_today(entry: dict[str, Any], now: datetime) -> bool:
    """Return True if today's date falls within a calendar entry's range."""
    start = entry.get("startDate")
    end = entry.get("endDate")
    if not isinstance(start, dict) or not isinstance(end, dict):
        return False
    try:
        start_md = (int(start["month"]), int(start["day"]))
        end_md = (int(end["month"]), int(end["day"]))
    except (KeyError, TypeError, ValueError):
        return False
    now_md = (now.month, now.day)
    if start_md <= end_md:
        return start_md <= now_md <= end_md
    # Range wraps the year end (e.g. Dec 31 -> Jan 1).
    return now_md >= start_md or now_md <= end_md


def _entry_vote(
    entry: dict[str, Any],
    now: datetime,
    now_minutes: int,
    applies: Callable[[dict[str, Any], datetime], bool],
) -> bool | None:
    """Vote on whether one schedule entry has the lights on right now.

    ``applies`` is a callable ``(entry, ref_date) -> bool`` returning True if the
    schedule runs on that date (day-of-week repetition for daily entries, the
    date range for calendar events).

    Returns:
        True  — now is inside this entry's on-window and it runs today.
        False — this entry is positively not lighting anything right now:
                either now is outside its window, or the window is same-day
                and the schedule doesn't run today at all.
        None  — the entry contributes nothing (disabled, no usable window, or
                a wrapping window whose day attribution is uncertain).

    A window that wraps past midnight (e.g. 22:00 -> 02:00) is split into a head
    segment that belongs to today and a tail segment that belongs to the
    schedule that started *yesterday*. When now is inside such a window but the
    segment's day doesn't apply, the vote is None rather than False: this
    assumes the device attributes a wrapping window to its start day (the night
    it begins); if the firmware instead keyed it to the end day the head/tail
    day checks would be inverted, and a False vote could report an on light as
    off. Same-day windows carry no such ambiguity, so a repetition that
    positively excludes today votes False — otherwise a weekdays-only schedule
    would leave the light reported on for the whole weekend.
    """
    if not entry.get("enable", True):
        return None
    window = _window_minutes(entry)
    if window is None:
        return None
    start, end = window
    inside = _now_in_window(now_minutes, start, end)

    if start < end:
        # Same-day window: lit only when now is inside it and the schedule
        # runs today.
        return inside and applies(entry, now)

    # Window wraps midnight.
    yesterday = now - timedelta(days=1)
    if inside:
        # The head segment (now >= start) belongs to today; the tail segment
        # (now < end) belongs to the run that started yesterday.
        ref = now if now_minutes >= start else yesterday
        return True if applies(entry, ref) else None
    # Outside the window entirely: this entry's lights are off right now no
    # matter which day the window is keyed to.
    return False


def _timer_schedule_is_on(data: dict[str, Any], now: datetime) -> bool | None:
    """Determine on/off from the device's timer schedule.

    In timer mode the device's persisted ``switchState`` stays ``2`` whether
    the schedule currently has the lights lit or not, so the running state has
    to be derived from the schedule windows. Each daily schedule and each
    calendar event is a single on-window; the lights are on while now is inside
    any window in effect today.

    Returns:
        True/False when the schedule positively determines the state, or None
        when there are no usable windows so the caller can fall back to
        treating timer mode as on.

    Calendar events and daily schedules are treated as additive (on if inside
    any of them). If calendar events actually override daily on their dates,
    this can only ever leave a window on that the device turned off — it never
    reports an on light as off, which keeps the fallback safe.
    """
    now_minutes = now.hour * 60 + now.minute
    decided = False
    for source, applies in (
        ("daily", _daily_applies_today),
        ("calendar", _calendar_active_today),
    ):
        entries = data.get(source)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            vote = _entry_vote(entry, now, now_minutes, applies)
            if vote is None:
                continue
            if vote:
                return True
            decided = True

    # No window said "on". If at least one applicable window said "off" the
    # schedule positively determines off; otherwise it's indeterminate.
    return False if decided else None


def _scheduled_effect_ids(data: dict[str, Any], now: datetime) -> list[Any]:
    """Return the effect ids the device's timer schedule uses, likeliest first.

    A stand-in for "what do these lights normally show" when nothing else
    says: the entry whose window is open right now, then the ones that run
    today, then the remaining daily entries. A calendar event outside its date
    range is left out, since a pattern scheduled for another season is a poor
    guess, and within each tier calendar events come before daily entries
    because an event covering today's date is the more specific of the two.

    An entry running the combined effect names no saved effect, so it stands
    for the effects in that rotation, in the order the device plays them.

    A daily entry set to run "today only" comes last within its tier. Nothing
    says which day it was set for, so the schedule maths counts it as running
    every day, and a one-off left over from an old occasion would otherwise
    outrank the entry that really runs every evening.
    """
    now_minutes = now.hour * 60 + now.minute
    combined = data.get("combinedEffect")
    rotation = combined.get("effectIds") if isinstance(combined, dict) else None
    if not isinstance(rotation, list):
        rotation = []
    # Each tier: (is a "today only" entry, the effect ids it stands for).
    tiers: tuple[list[tuple[bool, list[Any]]], ...] = ([], [], [])
    for source, applies in (
        ("calendar", _calendar_active_today),
        ("daily", _daily_applies_today),
    ):
        entries = data.get(source)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("enable", True):
                continue
            effect_id = entry.get("effectId")
            if effect_id is None:
                continue
            effect_ids = rotation if effect_id == COMBINED_EFFECT_ID else [effect_id]
            once = (
                source == "daily"
                and entry.get("repetition") == SCHEDULE_REPETITION_TODAY
            )
            if _entry_vote(entry, now, now_minutes, applies):
                tiers[0].append((once, effect_ids))
            elif applies(entry, now):
                tiers[1].append((once, effect_ids))
            elif source == "daily":
                tiers[2].append((once, effect_ids))
    ranked: list[Any] = []
    for tier in tiers:
        # sorted() is stable, so the order within each kind is kept.
        for _once, effect_ids in sorted(tier, key=lambda item: item[0]):
            ranked.extend(effect_ids)
    return ranked


def _build_solid_color_pixels(color_int: int) -> list[dict[str, Any]]:
    """Build a 30-entry pixel array for a solid color effect.

    Uses count=1 for the first pixel entry (the pattern repeats across the
    strip in STATIC mode). Remaining entries are zeroed.
    """
    return [
        {
            "index": i,
            "count": 1 if i == 0 else 0,
            "color": color_int if i == 0 else 0,
            "disable": False,
        }
        for i in range(_MAX_PIXEL_ENTRIES)
    ]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TrimlightConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up one light entity per Trimlight device.

    Devices added to the account later are picked up from coordinator updates,
    so a new controller appears without reloading the integration.
    """
    coordinator = entry.runtime_data
    known_ids: set[str] = set()

    # Registered once for the integration, however many accounts are set up.
    platform = async_get_current_platform()
    platform.async_register_entity_service(
        SERVICE_SHOW_PATTERN, SHOW_PATTERN_SCHEMA, "async_show_pattern"
    )
    platform.async_register_entity_service(
        SERVICE_SAVE_PATTERN, SAVE_PATTERN_SCHEMA, "async_save_pattern"
    )
    platform.async_register_entity_service(
        SERVICE_DELETE_PATTERN, DELETE_PATTERN_SCHEMA, "async_delete_pattern"
    )
    platform.async_register_entity_service(
        SERVICE_GET_PATTERNS,
        {},
        "async_get_patterns",
        supports_response=SupportsResponse.ONLY,
    )
    platform.async_register_entity_service(
        SERVICE_SET_OVERLAYS, SET_OVERLAYS_SCHEMA, "async_set_overlays"
    )
    platform.async_register_entity_service(
        SERVICE_CREATE_BACKUP, {}, "async_create_backup"
    )
    platform.async_register_entity_service(
        SERVICE_RESTORE_BACKUP, {}, "async_restore_backup"
    )
    platform.async_register_entity_service(
        SERVICE_GET_BACKUP,
        {},
        "async_get_backup",
        supports_response=SupportsResponse.ONLY,
    )

    def _add_new_devices() -> None:
        new_ids = set(coordinator.data or {}) - known_ids
        if new_ids:
            known_ids.update(new_ids)
            async_add_entities(
                TrimlightLight(coordinator, device_id)
                for device_id in sorted(new_ids)
            )

    _add_new_devices()
    entry.async_on_unload(coordinator.async_add_listener(_add_new_devices))


class TrimlightLight(
    CoordinatorEntity[TrimlightCoordinator], LightEntity, RestoreEntity
):
    """Represents a single Trimlight device as a HA light entity.

    Capabilities:
      - on / off
      - HS color picker (saves a static custom effect then activates it)
      - brightness control (mapped to the effect brightness field)
      - effect selection from the effects saved on the device
      - a pattern played without saving it (the ``show_pattern`` action)
      - patterns saved on the device as effects, listed and deleted again
        (the ``save_pattern``, ``get_patterns`` and ``delete_pattern``
        actions, which the pattern designer card is built on)
    """

    _attr_supported_color_modes = {ColorMode.HS}
    _attr_color_mode = ColorMode.HS
    _attr_supported_features = LightEntityFeature.EFFECT
    _attr_has_entity_name = True
    _attr_name = None

    def __init__(
        self, coordinator: TrimlightCoordinator, device_id: str
    ) -> None:
        super().__init__(coordinator)
        self._device_id = device_id
        # What log lines and messages call the controller: its id, masked.
        self._log_id = mask_id(device_id)
        self._attr_unique_id = device_id
        self._active_effect_name: str | None = None
        # The effect a light that was off when HA last restarted had been
        # showing, or the one a pattern from the show_pattern action took the
        # place of. Used only to bring that effect back when HA turns the
        # light on from off: unlike ``_active_effect_name`` it is not a claim
        # about what the strip shows, so nothing else acts on it.
        self._remembered_effect_name: str | None = None
        # time.monotonic() of the last command, or None while no command's
        # optimistic state is being held. A 0.0 sentinel would read as a live
        # cooldown on a host whose monotonic clock (usually time since boot)
        # is still below the cooldown length.
        self._last_command_time: float | None = None
        self._color_effect_id: int | None = None
        # What HA itself last saved to the controller, by effect id. The polled
        # effects list lags a save, so until a list fetched after the save
        # arrives these are the newer record of what the controller stores.
        self._own_saves: dict[Any, _OwnSave] = {}
        # The effects HA itself has saved as patterns, by effect id, for as
        # long as that same lag makes the polled list the older record. Until
        # then they are laid over it: a pattern is in the effect list as soon
        # as it is saved, and saving it again finds it there and does not
        # make a second one.
        self._own_patterns: dict[Any, _OwnPattern] = {}
        # Names, as ``name_key`` gives them, that HA cannot tell are taken on
        # the controller or free, each with the time.monotonic() from which a
        # report the controller is asked for settles it: those of new effects
        # whose save got no answer, and of patterns HA saved that a list then
        # left out. A pattern saved under one would be a second effect of
        # that name if the first is there after all, so none is until the
        # list says.
        self._names_in_doubt: dict[str, float] = {}
        # A delete HA sent without then managing to read the controller's
        # effect list, or None. Until a list asked for after it arrives,
        # there is no telling what the controller keeps, or under which ids,
        # and nothing saved on it is changed.
        self._unverified_delete: _SentDelete | None = None
        # Overlays HA sent without then managing to read the controller's
        # report, or None. Until one asked for after them arrives, the list
        # of overlays HA has may predate them, and sending it back with one
        # more change would undo them.
        self._unverified_overlays: _SentOverlays | None = None
        # time.monotonic() of a restore HA sent, until the controller's list
        # has been read after it, or None. See ``_RESTORE_SETTLE``.
        self._unverified_restore: float | None = None
        # The effects list as of the last coordinator update, to tell a list
        # that has just arrived from one delivered again unchanged (a failed
        # refresh notifies the entity with the data it already had).
        self._effects_seen: Any = self._data.get("effects")
        # time.monotonic() of a turn-on that powered the controller on without
        # managing to show anything, or None. HA shows the light on after it,
        # but nothing confirmed the strip was told what to show, so for a
        # while the next turn-on does not trust that "on" and tries again.
        self._reactivation_owed_since: float | None = None
        # What the controller reported running when that note was left.
        self._owed_while_running: tuple | None = None
        # time.monotonic() before which the controller is not to be sent a
        # command, because it is still coming on from off, or None.
        self._ready_at: float | None = None
        # The turn-on HA last sent, until a report from the controller shows
        # how it went, or None.
        self._unconfirmed: _SentTurnOn | None = None
        # The second try at a turn-on the controller did not take, while it
        # runs.
        self._retry_task: asyncio.Task[None] | None = None
        # time.monotonic() of a turn-off sent while the controller's last
        # report had it off already, or None. A controller that is off does
        # nothing with the first command it gets after a request to report,
        # whichever command that is, so this may have been the one.
        self._off_sent_while_off: float | None = None
        # Serializes this entity's commands: the check-then-act on the cached
        # color slot id would otherwise race when e.g. dragging the color
        # wheel fires several service calls, creating duplicate effects.
        # Taken before the coordinator's ``command_lock``, which has the
        # account's lights take turns.
        self._command_lock = asyncio.Lock()
        # Defaults so HA's frontend renders the color picker on first load.
        self._attr_hs_color = (0.0, 0.0)
        self._attr_brightness = 255
        # Seed on/off and brightness from coordinator data so the entity
        # doesn't report "unknown" and full brightness until the next poll.
        self._sync_from_data()

    async def async_added_to_hass(self) -> None:
        """Restore command-derived state the API can't report back.

        The device detail doesn't identify the running effect or the color
        the user last picked, so without restoring them every HA restart
        would blank the effect and reset the color slot to white.
        """
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None:
            effect = last.attributes.get(ATTR_EFFECT)
            if effect:
                self._active_effect_name = effect
            hs_color = last.attributes.get(ATTR_HS_COLOR)
            if isinstance(hs_color, (list, tuple)) and len(hs_color) == 2:
                self._attr_hs_color = (float(hs_color[0]), float(hs_color[1]))
            brightness = last.attributes.get(ATTR_BRIGHTNESS)
            if isinstance(brightness, (int, float)):
                self._attr_brightness = int(brightness)
        # The state above carries none of this for a light that was off, so
        # what the strip last showed is saved separately as well.
        extra = await self.async_get_last_extra_data()
        if extra is not None:
            self._restore_remembered(extra.as_dict())
        # The restore is a fallback, not the truth: anything the controller
        # reports about what it is running now beats a value saved before the
        # restart, which may be stale if the lights were changed meanwhile.
        # _sync_from_data returns early while the detail is stale, so the
        # restored values still stand in when there is nothing live to use.
        self._sync_from_data()

    async def async_will_remove_from_hass(self) -> None:
        """Drop a second try at a turn-on that is still under way."""
        if self._retry_task is not None:
            self._retry_task.cancel()
        await super().async_will_remove_from_hass()

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        """Keep what the strip was showing across a restart, even while off.

        Home Assistant stores no effect, colour or brightness for a light that
        is off, so restarting while the lights were off (most of the day, for
        outdoor lighting) forgot the effect, and a turn-on then had nothing to
        bring back.
        """
        return RestoredExtraData(
            {
                "effect": self._active_effect_name or self._remembered_effect_name,
                "hs_color": list(self._attr_hs_color),
                "brightness": self._attr_brightness,
            }
        )

    def _restore_remembered(self, data: dict[str, Any]) -> None:
        """Take back what ``extra_restore_state_data`` saved before a restart.

        The effect is kept only as the one to bring back when HA turns the
        light on from off. Taking it as the effect on the strip would be a
        guess once the light has been lit some other way, and a brightness
        change would then re-save it over whatever the strip is showing.
        """
        effect = data.get("effect")
        if isinstance(effect, str) and effect:
            self._remembered_effect_name = effect
        hs_color = data.get("hs_color")
        if (
            isinstance(hs_color, (list, tuple))
            and len(hs_color) == 2
            and all(_is_number(value) for value in hs_color)
        ):
            self._attr_hs_color = (float(hs_color[0]), float(hs_color[1]))
        brightness = data.get("brightness")
        if _is_number(brightness) and 0 <= brightness <= 255:
            self._attr_brightness = int(brightness)

    # ------------------------------------------------------------------ #
    # Helpers                                                              #
    # ------------------------------------------------------------------ #

    @property
    def _data(self) -> dict[str, Any]:
        """Return the coordinator data for this device."""
        return self.coordinator.data.get(self._device_id, {})

    @property
    def _effects(self) -> list[dict[str, Any]]:
        """Return the saved effects list for this device.

        The coordinator normalises a live detail's list, but data can also be
        carried forward or absent, so a missing or null list reads as empty.

        The patterns HA itself has just saved are laid over the polled
        list, which lags a save (see ``_own_patterns``): each stands in for
        the polled entry with its id, or is added at the end.
        """
        effects = self._data.get("effects")
        polled: list[dict[str, Any]] = effects if isinstance(effects, list) else []
        if not self._own_patterns:
            return polled
        merged: list[dict[str, Any]] = []
        placed: set[Any] = set()
        for effect in polled:
            effect_id = effect.get("id")
            # An id is a number. Anything else is nothing HA has saved, and
            # may not even be something a dict can be asked for.
            own = (
                self._own_patterns.get(effect_id)
                if isinstance(effect_id, (int, str))
                else None
            )
            if own is None:
                merged.append(effect)
            elif effect_id not in placed:
                merged.append(own.effect)
                placed.add(effect_id)
        merged.extend(
            own.effect
            for effect_id, own in self._own_patterns.items()
            if effect_id not in placed
        )
        return merged

    def _effect_by_name(self, name: str) -> dict[str, Any] | None:
        """Find a saved effect by name."""
        return next((e for e in self._effects if e.get("name") == name), None)

    def _known_effect(self) -> dict[str, Any] | None:
        """Return the saved effect HA believes the strip is showing, if any.

        Only an effect that can be activated by id counts. The colour slot is
        found through its cached id while it is too new to be in the polled
        effects list.
        """
        name = self._active_effect_name
        if name is None:
            return None
        effect = self._effect_by_name(name)
        if effect is not None and effect.get("id") is not None:
            return effect
        if (
            name == HA_COLOR_EFFECT_NAME
            and self._color_effect_id is not None
            and self._own_save(self._color_effect_id) is not None
        ):
            # Saved by HA, and no list fetched since says otherwise. Once one
            # has arrived without the slot, it was deleted in the Trimlight
            # app, and asking the controller for it would fail every time.
            return {"id": self._color_effect_id, "name": name}
        return None

    def _note_own_save(self, brightness: int, *effect_ids: Any) -> None:
        """Record what HA has just saved to the controller for an effect."""
        save = _OwnSave(brightness, time.monotonic())
        for effect_id in effect_ids:
            self._own_saves[effect_id] = save

    def _own_save(self, effect_id: Any) -> _OwnSave | None:
        """Return HA's own save of an effect while it is the newest record of it.

        ``_expire_own_saves`` drops it once a list fetched afresh has arrived.
        """
        return self._own_saves.get(effect_id)

    def _expire_own_saves(self) -> None:
        """Forget HA's own saves that a newly arrived effects list supersedes.

        Run as each coordinator update arrives, and judged by when its list was
        fetched, not when it is next looked at. A list counts only if it is
        new (not one delivered again unchanged), fetched afresh (not carried
        over from an earlier poll, nor left from before a failing detail
        fetch), and fetched after the window in which the cloud may still be
        catching up with a save. Such a list supersedes every save made before
        that window, and keeps having done so even if a carried-over list is
        all a later poll brings.
        """
        data = self._data
        effects = data.get("effects")
        if effects is self._effects_seen:
            return
        self._effects_seen = effects
        if (
            not isinstance(effects, list)
            or data.get("_detail_stale")
            or data.get("_effects_carried")
        ):
            return
        # The coordinator stamps when it fetched the detail; an update can
        # arrive well after that when another device's fetch keeps failing.
        fetched_at = data.get("_fetched_at")
        if not _is_number(fetched_at):
            fetched_at = time.monotonic()
        self._own_saves = {
            effect_id: save
            for effect_id, save in self._own_saves.items()
            if fetched_at - save.saved_at <= _COMMAND_COOLDOWN
        }
        asked_at = data.get("_asked_at")
        if _is_number(asked_at):
            # The same list supersedes the patterns HA saved before that
            # window, and settles which names are taken. Only a list the
            # controller was asked to report for does: one the cloud may
            # only be repeating can be from before the save, and taking it at
            # its word would free a name the controller still has, for a
            # second effect under it.
            for effect_id, own in list(self._own_patterns.items()):
                if fetched_at - own.saved_at > _COMMAND_COOLDOWN:
                    del self._own_patterns[effect_id]
                    self._check_own_pattern(effect_id, own, effects, asked_at)
            self._names_in_doubt = {
                key: settles_from
                for key, settles_from in self._names_in_doubt.items()
                if asked_at < settles_from
            }
        # And it is the list a delete that could not be checked was waiting
        # for, once it is one the controller was asked for long enough after
        # the delete. A list the cloud may only be repeating (it did not take
        # the request to report) counts once the window has passed.
        sent = self._unverified_delete
        if sent is not None and (
            (_is_number(asked_at) and asked_at - sent.sent_at >= _DELETE_CLEARANCE)
            or fetched_at - sent.sent_at > _COMMAND_COOLDOWN
        ):
            self._unverified_delete = None
            if self._lists(effects, sent.effect_id, sent.name):
                _LOGGER.warning(
                    "%s still lists the effect '%s' that Home Assistant sent"
                    " a delete for, so the controller did not act on it."
                    " Delete it again while the lights are on",
                    self._log_id,
                    sent.name,
                )
        # The same goes for overlays that could not be read back, and for a
        # restore, which is given longer to be carried out.
        overlays = self._unverified_overlays
        if overlays is not None and (
            (_is_number(asked_at) and asked_at - overlays.sent_at >= _DELETE_CLEARANCE)
            or fetched_at - overlays.sent_at > _COMMAND_COOLDOWN
        ):
            self._unverified_overlays = None
        restored = self._unverified_restore
        if restored is not None and (
            (_is_number(asked_at) and asked_at - restored >= _RESTORE_SETTLE)
            or fetched_at - restored > _COMMAND_COOLDOWN
        ):
            self._unverified_restore = None

    @staticmethod
    def _lists(effects: list[dict[str, Any]], effect_id: Any, name: str) -> bool:
        """Return whether a list has the effect with this id under this name.

        Both, to tell an effect that is still there from another one that
        has its id by now.
        """
        return any(
            effect.get("id") == effect_id and effect.get("name") == name
            for effect in effects
        )

    def _check_own_pattern(
        self,
        effect_id: Any,
        own: _OwnPattern,
        effects: list[dict[str, Any]],
        asked_at: float,
    ) -> None:
        """Say so when the controller's list does not bear out a save HA made.

        The cloud answers a save with success, and an id, whether or not the
        controller stores anything, so the list it reports once it has had
        time to catch up is the only word on that. From here on that list is
        what HA shows, so a pattern the controller never stored goes from the
        effect list again, and the log says why. Something changed in the
        Trimlight app in that same minute reads the same way, which is why it
        only says "may".

        The name is not free for a new effect until a report asked for a
        minute after ``asked_at`` leaves the pattern out as well: a
        controller that did not get a request to report answers with the
        report it sent before, which can be from before the save, and the
        pattern may be on it after all.
        """
        stored = next((e for e in effects if e.get("id") == effect_id), None)
        if stored is None:
            self._names_in_doubt[name_key(own.name)] = asked_at + _COMMAND_COOLDOWN
            _LOGGER.warning(
                "%s does not list the pattern '%s' that Home Assistant saved,"
                " so the controller may not have stored it. If it is still"
                " missing from the effect list in a minute, save it again"
                " while the lights are on",
                self._log_id,
                own.name,
            )
        elif stored.get("name") != own.name:
            _LOGGER.warning(
                "%s lists the pattern Home Assistant saved as '%s' under the"
                " name '%s'",
                self._log_id,
                own.name,
                stored.get("name"),
            )

    def _doubt_name(self, name: str) -> None:
        """Hold a name back from new effects after a save of one got no answer.

        Until a report the controller is asked for a minute on, which has had
        the time to show whether the effect is there after all.
        """
        self._names_in_doubt[name_key(name)] = time.monotonic() + _COMMAND_COOLDOWN

    def _effects_problem(self) -> str | None:
        """Say why the effects on the controller cannot be changed now, if so.

        A pattern is saved over the effect that has its name, or as a new
        one when none has, and an effect is deleted only when nothing on the
        controller uses it. Both are read off the controller's own list and
        schedule, so neither is done on one that never loaded, or that may
        have changed since it was last read: a second effect with the name
        of one already there is one of the things that stops Trimlight's
        cloud reading the controller at all (API error 12006). Nor after a
        delete whose outcome is still to be seen, or a restore (see
        ``_ids_in_doubt``).
        """
        data = self._data
        if not isinstance(data.get("effects"), list):
            return (
                "Home Assistant has not been able to read the effects saved"
                " on this controller."
            )
        in_doubt = self._ids_in_doubt()
        if in_doubt is not None:
            return in_doubt
        if data.get("_detail_stale") or data.get("_effects_carried"):
            return (
                "Home Assistant could not read the effects saved on this"
                " controller the last time it tried, so the list it has may"
                " be out of date."
            )
        return None

    def _ids_in_doubt(self) -> str | None:
        """Say so while there is no telling which effect has which id.

        After a delete whose outcome is still to be seen
        (``_unverified_delete``), and after a restore, which can give every
        effect another id (``_unverified_restore``). Until the controller's
        list has been read, nothing is saved on it: not a pattern, and not a
        brightness or a colour either, which are saved into an effect by its
        id.
        """
        if self._unverified_restore is not None:
            return (
                "Home Assistant restored this controller's backup moments ago"
                " and has not read its effects since, so it cannot tell what"
                " is saved on it now."
            )
        sent = self._unverified_delete
        if sent is None:
            return None
        return (
            "Home Assistant sent this controller a delete for"
            f" '{sent.name}' and has not been able to read its effects"
            " since, so it cannot tell what is saved on it now."
        )

    def _effects_in_use(self) -> dict[Any, str]:
        """Return the saved effects the controller itself uses, and what for.

        By effect id: the effects its daily timers and calendar events show,
        and the ones in its rotation of patterns. The Trimlight app refuses
        to delete a pattern a timer or the rotation uses ("pattern is being
        used"), and what a controller does with a timer whose effect is gone
        is not known, so Home Assistant leaves those alone as well. An entry
        that is switched off still names its effect, and counts. Effects with
        snow or lightning played over them are kept from a delete as well,
        but apart (see ``_effects_with_overlays``): those can be set from
        Home Assistant.
        """
        data = self._data
        used: dict[Any, str] = {}

        def note(effect_id: Any, what: str) -> None:
            if isinstance(effect_id, int) and effect_id != COMBINED_EFFECT_ID:
                used.setdefault(effect_id, what)

        for source, what in (
            ("daily", "a daily timer"),
            ("calendar", "a calendar event"),
        ):
            entries = data.get(source)
            for entry in entries if isinstance(entries, list) else ():
                if isinstance(entry, dict):
                    note(entry.get("effectId"), what)
        combined = data.get("combinedEffect")
        rotation = combined.get("effectIds") if isinstance(combined, dict) else None
        for effect_id in rotation if isinstance(rotation, list) else ():
            note(effect_id, "the rotation of patterns")
        return used

    def _effects_with_overlays(self) -> set[Any]:
        """Return the ids of the effects that snow or lightning plays over.

        From every entry of the list that names an effect, so that one Home
        Assistant cannot read whole still keeps its effect from a delete. An
        overlay left on an id that the controller then gives out again would
        play over whichever effect is saved under it next.
        """
        overlays = self._data.get("overlayEffects")
        return {
            overlay.get("targetEffect")
            for overlay in (overlays if isinstance(overlays, list) else ())
            if isinstance(overlay, dict)
        }

    def _overlays_problem(self) -> str | None:
        """Say why snow and lightning cannot be set on this controller now, if so.

        The controller keeps one list of them, which the API only takes
        whole, so it is changed only when Home Assistant has all of it: not
        on a controller that does not report it, and not while overlays sent
        moments ago have yet to show in a report (``_unverified_overlays``).
        """
        if read_overlays(self._data) is None:
            return (
                "This controller does not report the snow and lightning it"
                " plays, so they cannot be set from Home Assistant without"
                " changing those of its other effects."
            )
        sent = self._unverified_overlays
        if sent is not None:
            return (
                "Home Assistant sent this controller snow or lightning for"
                f" '{sent.name}' and has not been able to read them back since."
                " Try again in a minute."
            )
        return None

    def _slot_for(self, name: str, pattern: dict[str, Any]) -> Any:
        """Return the id to save a pattern under: an effect's, or -1 for a new one.

        A pattern takes the place of the saved effect that has its name, so
        that saving it again changes the one effect. Names are compared the
        way ``name_key`` does it.

        Raises ServiceValidationError when the pattern cannot be saved
        without risking what the controller keeps: when its list of effects
        cannot be relied on, when the name is not free and not one effect's
        to replace either, when it would be a new effect under a name that
        only an effect already there may keep, or when the controller is full.
        """
        problem = self._effects_problem()
        if problem is not None:
            raise ServiceValidationError(
                f"{problem} Try saving '{name}' again in a minute."
            )
        key = name_key(name)
        named = [
            effect
            for effect in self._effects
            if isinstance(effect.get("name"), str) and name_key(effect["name"]) == key
        ]
        if named:
            exact = [effect for effect in named if effect["name"] == name]
            if len(exact) != 1 and len(named) != 1:
                raise ServiceValidationError(
                    f"The controller has {len(named)} effects named '{name}',"
                    " give or take capitals and spaces, so there is no"
                    " telling which one to replace. Save the pattern under"
                    " another name, or delete all but one of them first."
                )
            existing = exact[0] if len(exact) == 1 else named[0]
            if existing.get("id") is None:
                raise ServiceValidationError(
                    f"The effect '{existing['name']}' cannot be replaced,"
                    " because the controller reports no id for it. Save the"
                    " pattern under another name."
                )
            if _effect_category(existing) != pattern["category"]:
                # Changing an effect from one kind into the other is nothing
                # this integration has ever sent a controller.
                raise ServiceValidationError(
                    f"'{existing['name']}' is saved as a different kind of"
                    " effect (a built-in animation is one kind, a pattern of"
                    " colours the other). Delete it first, or save the"
                    " pattern under another name."
                )
            return existing["id"]
        if key in self._names_in_doubt:
            raise ServiceValidationError(
                f"Home Assistant cannot tell yet whether an effect named"
                f" '{name}' is on the controller: Home Assistant saved one"
                " moments ago, and the controller's list has not caught up."
                " Try again in a minute."
            )
        if not _fit_for_a_new_effect(name):
            # Let through to save over the effect that had it, to the letter
            # (see _name_to_save), and that effect has left the list since:
            # deleted or renamed in the Trimlight app.
            raise ServiceValidationError(
                f"The effect '{name}' is no longer on the controller, and a"
                " new one is not saved under that name. Save the pattern"
                f" under a name of up to {PATTERN_NAME_MAX_LENGTH} letters,"
                " digits, spaces and apostrophes."
            )
        if len(self._effects) >= PATTERN_MAX_SAVED:
            raise ServiceValidationError(
                f"The controller already holds {PATTERN_MAX_SAVED} effects,"
                f" which is all it takes. Delete one before saving '{name}'"
                " as a new one."
            )
        return -1

    def _fallback_effect(self) -> tuple[dict[str, Any], str] | None:
        """Pick an effect to show when HA has no idea what was showing last.

        Returns the effect and where it came from, or None when the device has
        no saved effect HA can name. The timer schedule comes first because it
        is the one place the device itself says which pattern these lights are
        meant to show; the first saved effect is only better than a dark strip.

        The colour slot is never a candidate. HA may hold a different colour
        from the one the slot stores, and the next brightness change would
        re-save the slot with HA's, repainting the strip a colour nobody
        picked.

        A schedule carried over while the detail fetch fails is not consulted:
        it may no longer be the one on the controller.
        """
        usable = [
            e
            for e in self._effects
            if e.get("id") is not None
            and e.get("name")
            and e["name"] != HA_COLOR_EFFECT_NAME
        ]
        if not usable:
            return None
        if not self._data.get("_detail_stale"):
            for effect_id in _scheduled_effect_ids(self._data, dt_util.now()):
                scheduled = next((e for e in usable if e["id"] == effect_id), None)
                if scheduled is not None:
                    return scheduled, "its timer schedule"
        return usable[0], "its saved effects (the first one)"

    def _effect_to_resume(
        self, turning_on: bool, *, quiet: bool = False
    ) -> tuple[dict[str, Any] | None, bool]:
        """Return the effect to act on when a turn-on names no effect or colour.

        Also returns whether that effect is a guess. It is the effect HA
        believes the strip is showing, or, for a light being turned on, the
        one it was showing before HA last restarted or before a pattern from
        the show_pattern action took its place. When HA knows neither, an
        effect is picked, but only for a light that is being turned on: a
        light that is already on is showing something HA cannot name (a
        pattern played from the Trimlight app, say), and picking one for it
        would replace that.
        """
        known = self._known_effect()
        if known is not None:
            return known, False
        if not turning_on:
            return None, False
        name = self._remembered_effect_name
        if name is not None and self._active_effect_name is None:
            # Only while HA has seen no effect since: once it has, the
            # remembered effect is no longer the last one shown.
            remembered = self._effect_by_name(name)
            if remembered is not None and remembered.get("id") is not None:
                return remembered, False
        fallback = self._fallback_effect()
        if fallback is None:
            return None, False
        effect, source = fallback
        if not quiet:
            _LOGGER.info(
                "Home Assistant does not know which effect %s was last showing;"
                " picked '%s' from %s to turn it on with",
                self._log_id,
                effect["name"],
                source,
            )
        return effect, True

    def _running_signature(self) -> tuple | None:
        """Identify what the controller last reported running, by content."""
        current = self._data.get("currentEffect")
        return _effect_signature(current) if isinstance(current, dict) else None

    def _owe_reactivation(self) -> None:
        """Note that the strip may have been left dark by HA's own turn-on."""
        self._reactivation_owed_since = time.monotonic()
        self._owed_while_running = self._running_signature()

    def _reactivation_is_owed(self) -> bool:
        """Return True shortly after a turn-on that showed nothing.

        Only for as long as HA's own commands outrank polled data. After that
        the "on" HA shows comes from the controller, and whatever has happened
        to the light since (switched off and back on from the Trimlight app,
        say) is no longer that turn-on's business.

        Nor once a poll reports the controller running something other than
        what it reported when the note was left. A strip HA left dark goes on
        reporting the pattern it last ran; a different one means it has been
        lit some other way since, and re-activating would replace that.
        """
        if (
            self._reactivation_owed_since is None
            or time.monotonic() - self._reactivation_owed_since > _COMMAND_COOLDOWN
        ):
            return False
        if self._data.get("_detail_stale"):
            return True
        running = self._running_signature()
        return (
            self._owed_while_running is None
            or running is None
            or running == self._owed_while_running
        )

    def _on_its_timer(self) -> bool:
        """Return True if the controller is, as last polled, in timer mode.

        Not while a command's optimistic state is held: the polled switch
        state may then predate a power-on HA has just sent.
        """
        return (
            not self._in_cooldown()
            and self._data.get("switchState") == SWITCH_STATE_TIMER
        )

    def _effect_running_now(self) -> dict[str, Any] | None:
        """Return the saved effect the controller reports it is running, if any.

        Read from live data, not from what HA remembers, and only an effect
        that can be shown in HA and activated by id.
        """
        data = self._data
        current = data.get("currentEffect")
        if data.get("_detail_stale") or not isinstance(current, dict):
            return None
        running = _match_running_effect(current, self._effects)
        if running is None or running.get("id") is None or not running.get("name"):
            return None
        return running

    def _resolve_is_on(self, data: dict[str, Any]) -> bool | None:
        """Resolve the on/off state from coordinator data.

        Off and manual map directly from ``switchState``. In timer mode the
        persisted ``switchState`` stays ``2`` even after the schedule has
        turned the lights off, so the running state is derived from the
        schedule windows (falling back to "on" when it can't be determined).
        Returns None when there's no switch state to read.
        """
        switch_state = data.get("switchState")
        if switch_state is None:
            return None
        if switch_state == SWITCH_STATE_OFF:
            return False
        # Only derive the timer running-state from the schedule when the detail
        # is live. While a detail fetch is failing the carried-forward schedule
        # is stale and may no longer match the device, so fall back to "on".
        if switch_state == SWITCH_STATE_TIMER and not data.get("_detail_stale"):
            scheduled = _timer_schedule_is_on(data, dt_util.now())
            if scheduled is not None:
                return scheduled
        return True

    def _in_cooldown(self) -> bool:
        """Return True while a recent command's optimistic state is being held."""
        return (
            self._last_command_time is not None
            and time.monotonic() - self._last_command_time <= _COMMAND_COOLDOWN
        )

    def _sync_from_data(self) -> None:
        """Take on/off, brightness, the running effect and its colour from data.

        ``currentEffect`` carries the brightness, and on the controllers seen
        so far the running pattern itself, so changes made in the Trimlight app
        flow into HA. Identifying the running effect also keeps a later
        brightness-only command from falling through to the colour slot and
        repainting the strip. Stale carried-forward detail is skipped.
        """
        data = self._data
        is_on = self._resolve_is_on(data)
        if is_on is not None:
            self._attr_is_on = is_on
        if data.get("_detail_stale"):
            return
        current = data.get("currentEffect")
        if not isinstance(current, dict):
            return
        if isinstance(current.get("brightness"), int):
            self._attr_brightness = current["brightness"]

        running = _match_running_effect(current, self._effects)
        if running is not None and running.get("name"):
            self._active_effect_name = running["name"]
            if running["name"] == HA_COLOR_EFFECT_NAME and running.get("id") is not None:
                self._color_effect_id = running["id"]

        color = _running_color(current)
        if color is not None:
            self._attr_hs_color = _api_color_to_hs(color)

    def _state_snapshot(self) -> tuple[Any, ...]:
        """Capture the optimistic-state fields for rollback on failure."""
        return (
            self._attr_is_on,
            self._attr_hs_color,
            self._attr_brightness,
            self._active_effect_name,
        )

    def _restore_snapshot(self, snapshot: tuple[Any, ...]) -> None:
        """Roll back a failed command's optimistic write.

        Also drops the command cooldown so the next poll re-syncs immediately
        — the command may have partially applied (e.g. power-on succeeded but
        the effect activation failed).
        """
        (
            self._attr_is_on,
            self._attr_hs_color,
            self._attr_brightness,
            self._active_effect_name,
        ) = snapshot
        self._last_command_time = None
        self.async_write_ha_state()

    # ------------------------------------------------------------------ #
    # HA entity properties                                                 #
    # ------------------------------------------------------------------ #

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info for the HA device registry."""
        return DeviceInfo(
            identifiers={(DOMAIN, self._device_id)},
            name=self._data.get("name", self._device_id),
            manufacturer="Trimlight",
            model="Edge",
            sw_version=self._data.get("fwVersionName"),
        )

    @property
    def available(self) -> bool:
        """Return True if polling works and the device is online.

        ``super().available`` carries coordinator.last_update_success, so a
        cloud outage marks the entity unavailable instead of leaving it
        "available" with frozen state (which the README explicitly promises
        not to do).
        """
        return super().available and self._data.get("connectivity", 0) == 1

    def _handle_coordinator_update(self) -> None:
        """Sync state from coordinator, respecting the optimistic cooldown."""
        self._expire_own_saves()
        self._confirm_turn_on()
        # Not while a command is being sent, either. One that takes longer
        # than the cooldown (a cloud that times out and is tried again) would
        # have what it wrote replaced by data from before it, and the stamp
        # taken when it ends would then hold that old state for a minute more.
        if not self._in_cooldown() and not self._command_lock.locked():
            self._sync_from_data()
        self.async_write_ha_state()

    def _confirm_turn_on(self) -> None:
        """Check a turn-on HA has sent against what the controller now reports.

        The cloud answers a command with success whether or not the controller
        acts on it, so the only way to know a turn-on took is a report asked
        for once the controller has had time to come on. When that report
        says the controller is still off, the turn-on is sent once more, as a
        turn-on from off whatever HA believed the first time. A second report
        of "off" is taken at its word, and HA shows the light off.

        Only while HA's own command still outranks polled data. After that the
        light simply shows what the controller reports.
        """
        sent = self._unconfirmed
        if sent is None:
            return
        if not self._in_cooldown():
            self._unconfirmed = None
            return
        data = self._data
        asked_at = data.get("_asked_at")
        if (
            data.get("_detail_stale")
            or not _is_number(asked_at)
            or asked_at - sent.sent_at < _CONFIRM_AFTER
        ):
            # Not a report that can say: one from before the controller had
            # time to come on, or no fresh report at all.
            return
        if self._resolve_is_on(data) is not False:
            self._unconfirmed = None
            return
        if self._retry_task is not None and not self._retry_task.done():
            return
        waited = round(asked_at - sent.sent_at)
        if sent.again:
            self._unconfirmed = None
            # Stop holding "on": the sync that follows shows what it reports.
            self._last_command_time = None
            _LOGGER.warning(
                "%s still reports it is off %d s after Home Assistant sent"
                " the turn-on a second time. Showing it as off",
                self._log_id,
                waited,
            )
            return
        _LOGGER.warning(
            "%s reports it is off %d s after Home Assistant turned it on, so"
            " the controller did not act on the command. Sending the turn-on"
            " again",
            self._log_id,
            waited,
        )
        self._retry_task = self.coordinator.config_entry.async_create_background_task(
            self.hass,
            self._async_turn_on_again(sent),
            name=f"trimlight turn-on retry {self._log_id}",
        )

    async def _async_turn_on_again(self, sent: _SentTurnOn) -> None:
        """Send a turn-on the controller did not take a second time."""
        try:
            await self._async_turn_on(sent.kwargs, again=sent)
        except HomeAssistantError as err:
            # Nobody is waiting on this call, so the log is where it can go.
            _LOGGER.warning(
                "The second try at turning on %s ended with: %s",
                self._log_id,
                err,
            )
        finally:
            if self._unconfirmed is sent:
                # It ended before it got to send anything (its effect is no
                # longer saved, say). One second try is all there is, so the
                # next report is simply shown.
                self._unconfirmed = None

    @property
    def effect_list(self) -> list[str]:
        """Return the list of available effect names."""
        return [e["name"] for e in self._effects if e.get("name")]

    @property
    def effect(self) -> str | None:
        """Return the currently active effect name."""
        return self._active_effect_name

    # ------------------------------------------------------------------ #
    # Commands                                                             #
    # ------------------------------------------------------------------ #

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on the light.

        Supports:
          - Plain toggle:   powers on and, when the light was off, re-activates
            the effect the strip was last showing (or one HA picks when it
            does not know), so the controller is told what to display instead
            of being trusted to resume it. A light its timer has lit is shown
            what the controller reports running again, since leaving timer
            mode is a change of mode too. Any other light HA shows as on is
            only sent the power-on
          - ATTR_EFFECT:    activates the named saved effect
          - ATTR_HS_COLOR:  saves a solid static color effect then activates it
          - ATTR_BRIGHTNESS: re-saves the effect HA knows is showing (named
            effect or the color slot) with the new brightness. It never
            replaces a running effect with a solid color, and never writes the
            brightness into an effect HA only picked: for a light that is on
            it refuses, and a light that is off is turned on anyway and the
            call then reports that the brightness was not applied

        A light that is off is turned on the way a controller was measured to
        need (see the notes on ``_REPORT_CLEARANCE``): not straight after a
        poll, the effect before anything is saved, and the save only once the
        controller has come on. That makes a turn-on from off with a
        brightness or a colour take about ten seconds to return; the strip
        lights sooner, as it last looked, and takes the new brightness or
        colour at the end.

        Raises HomeAssistantError when the cloud command fails, after rolling
        back the optimistic state, so the failure is visible in the UI instead
        of being silently swallowed.
        """
        await self._async_turn_on(kwargs)

    async def async_show_pattern(self, **kwargs: Any) -> None:
        """Play a pattern built from the action's fields, without saving it.

        The ``trimlight_edge.show_pattern`` action. The pattern is either a run of
        colours with a number of bulbs for each, or one of the controller's
        built-in animations (see ``pattern.build_pattern``), and goes to the
        API's preview endpoint, so it takes up none of the controller's
        saved effects. Named no brightness, it gets the one the light has.

        It is sent as a turn-on that ends with the pattern in an effect's
        place, with all that a turn-on does for a light that is off: the
        distance from the poll, the check that the controller took it, and
        the second try if it did not. A light that is off is brought on first
        with what a plain turn-on would show, since a controller that is off
        does not show a pattern (see the notes on ``_ATTR_PATTERN``). That
        takes some ten seconds; a light that is on shows the pattern at once.
        A light its Trimlight timer has lit is on, but gets the pattern as
        one that is off does: the power-on takes the controller off its
        timer, and a pattern sent straight after that was never tried.

        While the pattern shows, the light has no effect to name, so a
        brightness on its own is refused: the pattern is not saved, and a
        brightness is saved into an effect. Calling the action again with
        another brightness is how to change it. Once the light has been off,
        a plain turn-on brings back the effect the pattern took the place of.

        Raises ServiceValidationError when the fields do not describe one
        pattern, and HomeAssistantError when the cloud command fails.
        """
        pattern = build_pattern(kwargs, self._attr_brightness)
        await self._async_turn_on({_ATTR_PATTERN: pattern})

    async def async_save_pattern(self, **kwargs: Any) -> None:
        """Save a pattern on the controller under a name, and show it.

        The ``trimlight_edge.save_pattern`` action. It takes what ``show_pattern``
        takes and a name. The pattern is saved as one of the controller's
        effects, over the effect that has that name if there is one and as a
        new one if not, and is then shown: from there on it is an effect like
        any other, in the effect list, with a brightness that can be changed.

        It is sent as a turn-on that ends with the save and the effect in a
        pattern's place (see the notes on ``_ATTR_SAVE``), so a light that is
        off, or that its Trimlight timer has lit, is brought on first and the
        call takes some ten to twenty seconds, as for a pattern.

        Raises ServiceValidationError when the fields do not describe one
        pattern or it cannot be saved safely (see ``_slot_for``), before
        anything is sent, and HomeAssistantError when a cloud command fails.
        """
        name = self._name_to_save(kwargs[ATTR_NAME])
        if name_key(name) == name_key(HA_COLOR_EFFECT_NAME):
            # The colour picker finds its effect by this name and overwrites
            # it with each colour picked.
            raise ServiceValidationError(
                f"'{HA_COLOR_EFFECT_NAME}' is the effect Home Assistant keeps"
                " for the colour picker. Save the pattern under another name."
            )
        fields = {key: value for key, value in kwargs.items() if key != ATTR_NAME}
        pattern = build_pattern(fields, self._attr_brightness)
        await self._async_turn_on({_ATTR_SAVE: _PatternToSave(name, pattern)})

    def _name_to_save(self, given: str) -> str:
        """Return the name to save a pattern under, checked and tidied up.

        A name that is, to the letter, the name of an effect the controller
        already has is taken as it is: that effect is saved over under the
        name it has, the way a change of brightness has always saved it.
        Controllers hold effects named in ways Home Assistant would not name
        one, with a full stop or a curved apostrophe in them or longer than
        the limit, and they are to be changed like any other.

        Any other name has to keep to the rules of ``pattern.pattern_name``,
        and comes back tidied up. Raises ServiceValidationError if it does
        not.
        """
        if any(effect.get("name") == given for effect in self._effects):
            return given
        try:
            return pattern_name(given)
        except vol.Invalid as err:
            raise ServiceValidationError(
                f"{err.error_message[:1].upper()}{err.error_message[1:]}."
            ) from err

    async def async_delete_pattern(self, name: str) -> None:
        """Delete one of the effects saved on the controller, and see it gone.

        The ``trimlight_edge.delete_pattern`` action. Any saved effect can be
        named, whether it was saved from Home Assistant or in the Trimlight
        app, apart from the colour picker's own.

        The delete is sent on its own, and changes nothing about what the
        lights are doing. That is also why it is only sent to a light that is
        on: a controller that is off acts on a command only as part of a
        turn-on (see the notes on ``_REPORT_CLEARANCE``). The controller's
        effect list is then read until the effect is gone from it, and the
        call returns once it is, which takes some ten seconds (see the notes
        on ``_DELETE_CLEARANCE``). Other commands for the light wait until
        then. A pattern saved moments ago is first looked for in that list
        (see ``_see_listed``): only an effect the list had can be seen to
        have gone from it.

        Raises ServiceValidationError when there is no such effect, or when
        deleting it is not known to be safe: while the light is off, while
        the controller's list of effects cannot be relied on, while one of
        the controller's timers or its rotation uses the effect, while snow
        or lightning plays over it, or while it is what the strip is
        showing. Raises HomeAssistantError
        when the cloud refuses the delete, when the controller still lists
        the effect afterwards, or when its list could not be read to tell.
        """
        async with self._command_lock, self.coordinator.command_lock:
            effect_id = self._effect_to_delete(name)

            # The controller is not asked to report between the delete and
            # the first look at its list, so the poll stays away until then.
            self.coordinator.leave_alone(self._device_id, _QUIET_LIMIT)
            # None until a list asked for since the delete has been read.
            listed: bool | None = None
            sent_at: float | None = None
            unanswered: TrimlightApiError | None = None
            try:
                await self._wait_until_ready()
                await self._wait_clear_of_commands()
                if not self._lists(self._polled_effects(), effect_id, name):
                    # Known from Home Assistant's own save of it alone.
                    effect_id = await self._see_listed(name, effect_id)
                await self._wait_out_a_poll()
                sent_at = time.monotonic()
                try:
                    await self.coordinator.api.delete_effect(
                        self._device_id, effect_id
                    )
                except TrimlightApiError as err:
                    if err.code is not None:
                        # The cloud refused it, and sent the controller
                        # nothing: there is nothing to look for.
                        sent_at = None
                        raise HomeAssistantError(
                            f"Failed to delete '{name}' from {self.entity_id}:"
                            f" {err}"
                        ) from err
                    # No answer, so no telling whether it was passed on. The
                    # controller's list says.
                    unanswered = err
                # A call that is cancelled while it looks leaves this much
                # of the wait to whatever is sent next.
                self._ready_at = time.monotonic() + _DELETE_CLEARANCE
                for _ in range(_DELETE_LOOKS):
                    await _pause(_DELETE_CLEARANCE)
                    self.coordinator.leave_alone(self._device_id, 0.0)
                    effects = await self._read_effects(sent_at)
                    if effects is None:
                        continue
                    listed = self._lists(effects, effect_id, name)
                    if not listed:
                        break
            finally:
                self.coordinator.leave_alone(self._device_id, 0.0)
                if sent_at is not None and listed is None:
                    # Not known to be gone, nor to be there. Until a list
                    # says, nothing else saved on the controller is changed.
                    self._unverified_delete = _SentDelete(name, effect_id, sent_at)

            problem: str | None = None
            if listed is None:
                problem = (
                    f"Sent the delete for '{name}' to {self.entity_id}, but"
                    " could not read the controller's effects afterwards to"
                    " see it carried out"
                    + (f" ({unanswered})" if unanswered is not None else "")
                    + ". Home Assistant looks again with its next updates;"
                    " until then, nothing saved on the controller can be"
                    " changed from here."
                )
            elif listed and unanswered is not None:
                problem = (
                    f"Failed to delete '{name}' from {self.entity_id}:"
                    f" {unanswered}"
                )
            elif listed:
                problem = (
                    f"The controller still lists '{name}' after the delete,"
                    " so it did not act on it. Check that the lights are on,"
                    " and try again."
                )
            else:
                # Gone, and with it whatever HA kept on that effect.
                self._own_patterns.pop(effect_id, None)
                self._own_saves.pop(effect_id, None)
                if self._remembered_effect_name == name:
                    self._remembered_effect_name = None
                # The ids in the list just read are the controller's own as
                # of now. The colour picker's effect is found in it again by
                # its name, in case the id HA holds for it is no longer its
                # own.
                slot = self._effect_by_name(HA_COLOR_EFFECT_NAME)
                if slot is not None and slot.get("id") is not None:
                    self._color_effect_id = slot["id"]
                elif self._color_effect_id == effect_id:
                    self._color_effect_id = None
            # The looks were polls like any other, which a light takes
            # nothing from while it has a command under way. However the
            # delete went, the light shows what they brought.
            if not self._in_cooldown():
                self._sync_from_data()
            self.async_write_ha_state()
            if problem is not None:
                raise HomeAssistantError(problem) from unanswered

    def _effect_to_delete(self, name: str) -> Any:
        """Return the id of the effect a delete names, if it is safe to delete.

        Raises ServiceValidationError when there is no such effect, or when
        deleting it is not known to be safe (see ``async_delete_pattern``).
        """
        if name_key(name) == name_key(HA_COLOR_EFFECT_NAME):
            raise ServiceValidationError(
                f"'{HA_COLOR_EFFECT_NAME}' is the effect Home Assistant"
                " keeps for the colour picker, and it would only make it"
                " again for the next colour picked."
            )
        effect = self._effect_by_name(name)
        if effect is None or effect.get("id") is None:
            raise ServiceValidationError(
                f"Effect '{name}' not found on device {self._log_id}"
            )
        effect_id = effect["id"]
        problem = self._effects_problem()
        if problem is not None:
            raise ServiceValidationError(
                f"{problem} Try deleting '{name}' again in a minute."
            )
        if not self._attr_is_on:
            raise ServiceValidationError(
                f"Turn the light on before deleting '{name}': a"
                " controller that is off does not act on a delete."
            )
        used_by = self._effects_in_use().get(effect_id)
        if used_by is not None:
            raise ServiceValidationError(
                f"'{name}' is used by {used_by} on the controller. Take"
                " it out of there in the Trimlight app before deleting"
                " it."
            )
        if effect_id in self._effects_with_overlays():
            raise ServiceValidationError(
                f"'{name}' has snow or lightning played over it on the"
                " controller. Turn those off first, then delete it."
            )
        if self._active_effect_name == name:
            # What a controller does when the effect it is showing is
            # deleted was never measured: the lab moved the strip on to
            # another effect before it deleted its own.
            raise ServiceValidationError(
                f"'{name}' is what the lights are showing. Show another"
                " effect or pattern first, then delete it."
            )
        return effect_id

    def _saved_but_not_listed(self, effect_id: Any) -> bool:
        """Return whether an effect is a pattern HA saved that no list has shown.

        Home Assistant's own word for it is then all there is (see
        ``_own_patterns``).
        """
        return (
            isinstance(effect_id, (int, str))
            and effect_id in self._own_patterns
            and not any(
                effect.get("id") == effect_id for effect in self._polled_effects()
            )
        )

    def _polled_effects(self) -> list[dict[str, Any]]:
        """Return the effects as the controller last reported them itself.

        Without the patterns Home Assistant has just saved laid over them,
        which is what ``_effects`` adds.
        """
        effects = self._data.get("effects")
        return effects if isinstance(effects, list) else []

    async def _see_listed(
        self,
        name: str,
        effect_id: Any,
        check: Callable[[str], Any] | None = None,
        doing: str = "deleting it",
    ) -> Any:
        """Read the controller's list until it has a pattern HA saved; return its id.

        For the delete of a pattern saved moments ago, which Home Assistant
        knows from its own save alone (see ``_own_patterns``). A delete is
        taken to have worked when the effect is gone from the controller's
        list, and that says something only about an effect the list had. A
        save is answered with success, and with an id, whether or not the
        controller stores anything, and the list lags a save that was
        stored. So the list is read first, a few times if need be, until it
        has the effect under the id and the name it is to be deleted by.

        The same goes for snow and lightning, which are set on an effect by
        its id: ``check`` is then what looks at the effect again, in place of
        ``_effect_to_delete``, and ``doing`` what the message says to try
        again.

        Raises ServiceValidationError when it does not come to have it, or
        when what it then says rules the delete out.
        """
        for look in range(_DELETE_LOOKS):
            if look:
                await _pause(_DELETE_CLEARANCE)
            self.coordinator.leave_alone(self._device_id, 0.0)
            effects = await self._read_effects(time.monotonic())
            if effects is not None and self._lists(effects, effect_id, name):
                break
        else:
            raise ServiceValidationError(
                f"Home Assistant saved '{name}' moments ago, and the"
                " controller's list of effects does not show it under that"
                f" name, so the controller may not have stored it. Try"
                f" {doing} again in a minute."
            )
        # The list that has it is news like any other: of a timer that now
        # uses the effect, say.
        effect_id = (check or self._effect_to_delete)(name)
        self.coordinator.leave_alone(self._device_id, _QUIET_LIMIT)
        return effect_id

    async def _wait_out_a_poll(self) -> None:
        """Wait while a poll is under way that has yet to ask for a report.

        For a delete, which no request to report was ever sent straight
        behind. New polls are kept away by then, and the one under way asks
        within a second or two. Only so many looks, as for a turn-on, so
        that a poll stuck on a cloud that does not answer cannot hold a
        delete back for good.
        """
        for _ in range(_CLEARANCE_LOOKS):
            if not self.coordinator.is_about_to_ask(self._device_id):
                return
            await _pause(1.0)

    async def _read_effects(self, asked_since: float) -> list[dict[str, Any]] | None:
        """Have the controller report now, and return the effects it lists.

        None when no report asked for after ``asked_since`` came of it (see
        ``_read_report``).
        """
        data = await self._read_report(asked_since)
        return None if data is None else data["effects"]

    async def _read_report(self, asked_since: float) -> dict[str, Any] | None:
        """Have the controller report now, and return what it reports.

        None when no report asked for after ``asked_since`` came of it: the
        cloud could not be reached or did not take the request, the poll is
        being kept away for the sake of another light that is coming on, or
        the controller is offline. A report without its list of effects, or
        with one carried over from before, counts as none.

        The report is a poll like the scheduled ones, of every controller of
        the account, and reaches every light the same way.
        """
        await self.coordinator.async_refresh()
        data = self._data
        asked_at = data.get("_asked_at")
        if (
            not isinstance(data.get("effects"), list)
            or data.get("_detail_stale")
            or data.get("_effects_carried")
            or not _is_number(asked_at)
            or asked_at < asked_since
        ):
            return None
        return data

    async def async_get_patterns(self) -> ServiceResponse:
        """Describe the effects saved on the controller.

        The ``trimlight_edge.get_patterns`` action, which answers with data and
        changes nothing. Each effect comes in the fields ``save_pattern``
        would take for it (see ``pattern.describe_effect``), so that the
        designer card can show it and save it again changed, with whether
        a timer or the rotation on the controller uses it, and whether snow
        or lightning plays over it: either keeps it from being deleted.

        Read from what the last poll brought, with Home Assistant's own
        saves and deletes since laid over it. Nothing is asked of the cloud.
        """
        in_use = self._effects_in_use()
        # A controller that does not report its overlays has none to show.
        overlays = read_overlays(self._data) or []
        patterns: list[dict[str, Any]] = []
        for effect in self._effects:
            effect_id = effect.get("id")
            if effect_id is None or not isinstance(effect.get("name"), str):
                # Nothing a pattern could be saved over, or shown by.
                continue
            described = describe_effect(effect, _effect_category(effect))
            own = self._own_save(effect_id)
            if own is not None:
                # A brightness HA has set since the list was fetched.
                described[ATTR_BRIGHTNESS] = own.brightness
            described["in_use"] = effect_id in in_use
            described[ATTR_SNOW], described[ATTR_LIGHTNING] = overlays_on(
                overlays, effect_id
            )
            patterns.append(described)
        return {
            "patterns": patterns,
            # Every effect counts towards what the controller can hold, the
            # ones that are left out above as well.
            "count": len(self._effects),
            "max_patterns": PATTERN_MAX_SAVED,
            "reserved_names": [HA_COLOR_EFFECT_NAME],
            # Why nothing can be saved or deleted right now, or None.
            "problem": self._effects_problem(),
            # Why snow and lightning cannot be set right now, or None.
            "overlays_problem": self._overlays_problem(),
            "on_timer": self._on_its_timer(),
        }

    async def async_set_overlays(self, name: str, **kwargs: Any) -> None:
        """Set the snow and lightning the controller plays over a saved effect.

        The ``trimlight_edge.set_overlays`` action. ``snow`` and ``lightning``
        each turn theirs on or off, and one that is left out stays as the
        controller has it. Whenever the controller shows the effect, whether
        Home Assistant, its timer or the Trimlight app has it shown, what is
        on plays over it.

        The controller keeps one list of overlays for all its effects, which
        the API only takes whole, so the list goes back with the overlays of
        every other effect as the controller reports them (see
        ``overlay.with_overlays``). That is from a report read just before
        the list is sent, not from the last poll, which can be half a minute
        old: a change made in the Trimlight app since would be undone. The
        list is sent the way a delete is, and for the same reasons (see the
        notes on ``_DELETE_CLEARANCE``): on its own, to a light that is on,
        and then looked for in the controller's report until it shows there,
        which takes some ten seconds. An effect that already has what is
        asked for is sent nothing. A pattern saved moments ago is first
        looked for in the controller's list, as for a delete (see
        ``_see_listed``): the list goes to the controller by the effect's id.

        Raises ServiceValidationError when neither overlay is named, when
        there is no such effect, or when the overlays cannot be set safely:
        while the light is off, or while the controller's list of effects or
        of overlays cannot be relied on (see ``_overlays_problem``). Raises
        HomeAssistantError when the cloud refuses them, when the controller's
        report does not show them afterwards, or when it could not be read to
        tell, or to see first what the controller has.
        """
        snow: bool | None = kwargs.get(ATTR_SNOW)
        lightning: bool | None = kwargs.get(ATTR_LIGHTNING)
        if snow is None and lightning is None:
            raise ServiceValidationError(
                f"Say whether '{ATTR_SNOW}', '{ATTR_LIGHTNING}' or both are to"
                f" be on or off for '{name}'."
            )
        async with self._command_lock, self.coordinator.command_lock:
            # Refused here, before anything is sent, when they cannot be set
            # safely. What to send is worked out once the report is read.
            effect_id = self._effect_for_overlays(name)

            # Nothing asks the controller to report between the overlays and
            # the first look at its report, as for a delete.
            self.coordinator.leave_alone(self._device_id, _QUIET_LIMIT)
            # None until a report asked for since they were sent has been read.
            seen: bool | None = None
            sent_at: float | None = None
            unanswered: TrimlightApiError | None = None
            try:
                await self._wait_until_ready()
                await self._wait_clear_of_commands()
                if self._lists(self._polled_effects(), effect_id, name):
                    await self._read_overlays_now(name)
                else:
                    # Known from Home Assistant's own save alone. The list
                    # read until it has the effect brings the controller's
                    # overlays as of now, too.
                    await self._see_listed(
                        name,
                        effect_id,
                        self._effect_for_overlays,
                        "setting its snow and lightning",
                    )
                planned = self._overlays_to_send(name, snow, lightning)
                if planned is None:
                    return
                effect_id, overlays, shown = planned
                await self._wait_out_a_poll()
                sent_at = time.monotonic()
                try:
                    await self.coordinator.api.set_overlays(
                        self._device_id, overlays
                    )
                except TrimlightApiError as err:
                    if err.code is not None:
                        # The cloud refused them, and sent the controller
                        # nothing: there is nothing to look for.
                        sent_at = None
                        raise HomeAssistantError(
                            f"Failed to set the snow and lightning of '{name}'"
                            f" on {self.entity_id}: {err}"
                        ) from err
                    unanswered = err
                self._ready_at = time.monotonic() + _DELETE_CLEARANCE
                for _ in range(_DELETE_LOOKS):
                    await _pause(_DELETE_CLEARANCE)
                    self.coordinator.leave_alone(self._device_id, 0.0)
                    data = await self._read_report(sent_at)
                    reported = None if data is None else read_overlays(data)
                    if reported is None:
                        continue
                    seen = overlays_on(reported, effect_id) == shown
                    if seen:
                        break
            finally:
                self.coordinator.leave_alone(self._device_id, 0.0)
                if sent_at is not None and seen is None:
                    # Not known to have taken, nor not to have. Until a report
                    # says, the list HA has is not sent back changed.
                    self._unverified_overlays = _SentOverlays(
                        name, effect_id, sent_at
                    )

            problem: str | None = None
            if seen is None:
                problem = (
                    f"Sent the snow and lightning for '{name}' to"
                    f" {self.entity_id}, but could not read the controller's"
                    " report afterwards to see them carried out"
                    + (f" ({unanswered})" if unanswered is not None else "")
                    + ". Home Assistant looks again with its next updates."
                )
            elif not seen and unanswered is not None:
                problem = (
                    f"Failed to set the snow and lightning of '{name}' on"
                    f" {self.entity_id}: {unanswered}"
                )
            elif not seen:
                problem = (
                    f"The controller does not show the snow and lightning"
                    f" sent for '{name}', so it did not act on them. Check"
                    " that the lights are on, and try again."
                )
            # The looks were polls like any other (see async_delete_pattern).
            if not self._in_cooldown():
                self._sync_from_data()
            self.async_write_ha_state()
            if problem is not None:
                raise HomeAssistantError(problem) from unanswered

    async def _read_overlays_now(self, name: str) -> None:
        """Read the controller's report before its overlays are sent back changed.

        The list goes back whole, so it is worked out from what the
        controller has now (see ``async_set_overlays``). A controller that is
        on was measured to take a command straight after a request to
        report, as ``_see_listed`` has it do, and it is read the same few
        times: the poll can still be kept away for a moment by a light of
        the account that has just come on.

        Raises HomeAssistantError when no report could be read: nothing has
        been sent then.
        """
        for look in range(_DELETE_LOOKS):
            if look:
                await _pause(_DELETE_CLEARANCE)
            self.coordinator.leave_alone(self._device_id, 0.0)
            data = await self._read_report(time.monotonic())
            if data is not None and read_overlays(data) is not None:
                break
        else:
            raise HomeAssistantError(
                f"Could not read the controller's report to see the snow and"
                f" lightning it has now, so nothing was sent for '{name}'."
                " Try again in a minute."
            )
        self.coordinator.leave_alone(self._device_id, _QUIET_LIMIT)

    def _overlays_to_send(
        self, name: str, snow: bool | None, lightning: bool | None
    ) -> tuple[int, list[dict[str, int]], tuple[bool, bool]] | None:
        """Return what to send for an effect to get the overlays asked for.

        The effect's id, the controller's whole list of overlays as it is to
        be, and whether snow and lightning are then to play over the effect.
        None when they already are as asked. Raises ServiceValidationError
        when they cannot be set safely (see ``async_set_overlays``).
        """
        effect_id = self._effect_for_overlays(name)
        # Read whole: _effect_for_overlays has made sure it can be.
        overlays = read_overlays(self._data) or []
        now = overlays_on(overlays, effect_id)
        shown = (
            now[0] if snow is None else snow,
            now[1] if lightning is None else lightning,
        )
        if shown == now:
            return None
        return effect_id, with_overlays(overlays, effect_id, *shown), shown

    def _effect_for_overlays(self, name: str) -> int:
        """Return the id of the effect a set_overlays call names, if it is safe.

        Raises ServiceValidationError when there is no such effect, or when
        its overlays cannot be set safely (see ``async_set_overlays``).
        """
        effect = self._effect_by_name(name)
        effect_id = None if effect is None else effect.get("id")
        if not isinstance(effect_id, int) or isinstance(effect_id, bool):
            raise ServiceValidationError(
                f"Effect '{name}' not found on device {self._log_id}"
            )
        problem = self._effects_problem()
        if problem is not None:
            raise ServiceValidationError(
                f"{problem} Try setting the snow and lightning of '{name}'"
                " again in a minute."
            )
        problem = self._overlays_problem()
        if problem is not None:
            raise ServiceValidationError(problem)
        if not self._attr_is_on:
            raise ServiceValidationError(
                f"Turn the light on before setting the snow and lightning of"
                f" '{name}': a controller that is off does not act on them."
            )
        return effect_id

    async def async_create_backup(self) -> None:
        """Have Trimlight's cloud back this controller up, and see that it holds it.

        The ``trimlight_edge.create_backup`` action. The cloud holds one
        backup of each controller (its API answers with one), so this one
        takes the place of the one before it. It is labelled with
        the time it is made (see ``backup.backup_label``), and the call
        returns once the cloud holds a backup with that label, or one that
        is not the backup it held before, which takes a few seconds: it may
        write the time its own way.

        Sent the way a delete is (see the notes on ``_BACKUP_SETTLE``), in
        case the cloud asks the controller for what it holds. A backup that
        got no answer is looked for all the same.

        Raises ServiceValidationError while the light is off, and
        HomeAssistantError when the backup the cloud holds cannot be read
        beforehand, when the cloud refuses the new one, or when it does not
        then hold it.
        """
        async with self._command_lock, self.coordinator.command_lock:
            if not self._attr_is_on:
                raise ServiceValidationError(
                    f"Turn the light on before backing up {self.entity_id}: a"
                    " controller that is off does not act on a command on its"
                    " own."
                )
            try:
                before = await self.coordinator.api.get_backup(self._device_id)
            except TrimlightApiError as err:
                # Nothing is sent that could not be told apart from it.
                raise HomeAssistantError(
                    f"Could not read the backup of {self.entity_id} before"
                    f" making a new one: {err}"
                ) from err
            # Read from disk the first time, so not in the event loop.
            eastern = await dt_util.async_get_time_zone(FALLBACK_TIME_ZONE)
            label = backup_label(dt_util.now(), eastern)
            self.coordinator.leave_alone(self._device_id, _QUIET_LIMIT)
            unanswered: TrimlightApiError | None = None
            unread: TrimlightApiError | None = None
            held: dict[str, Any] | None = None
            try:
                await self._wait_until_ready()
                await self._wait_clear_of_commands()
                await self._wait_out_a_poll()
                try:
                    await self.coordinator.api.create_backup(self._device_id, label)
                except TrimlightApiError as err:
                    if err.code is not None:
                        raise HomeAssistantError(
                            f"Failed to back up {self.entity_id}: {err}"
                        ) from err
                    # No answer: whether the cloud made it, what it holds says.
                    unanswered = err
                self._ready_at = time.monotonic() + _DELETE_CLEARANCE
                for _ in range(_BACKUP_LOOKS):
                    await _pause(_BACKUP_SETTLE)
                    try:
                        held = await self.coordinator.api.get_backup(self._device_id)
                    except TrimlightApiError as err:
                        unread = err
                        continue
                    if _backup_key(held) is not None and (
                        same_backup_time(_backup_label_of(held), label)
                        or _backup_marks(held) != _backup_marks(before)
                    ):
                        return
            finally:
                self.coordinator.leave_alone(self._device_id, 0.0)
        if held is None and unread is not None:
            raise HomeAssistantError(
                f"Sent the backup of {self.entity_id}, but could not read what"
                f" Trimlight's cloud holds afterwards to see it made: {unread}"
            ) from unread
        if unanswered is not None:
            raise HomeAssistantError(
                f"Failed to back up {self.entity_id}: {unanswered}"
            ) from unanswered
        raise HomeAssistantError(
            f"Trimlight's cloud answered the backup of {self.entity_id} with"
            " success, but does not hold it. Try again in a minute."
        )

    async def async_restore_backup(self) -> None:
        """Put this controller back the way Trimlight's cloud has it backed up.

        The ``trimlight_edge.restore_backup`` action, for the backup the
        cloud holds (see ``async_create_backup``), whoever made it. What the
        backup has takes the place of what the controller holds now, so an
        effect saved since the backup was made can be gone.

        Sent once, on its own, to a light that is on (see the notes on
        ``_RESTORE_SETTLE``). The ids of the controller's effects can all
        change with it, so from then on nothing Home Assistant kept about
        them stands: the patterns it has just saved, the names it is unsure
        of, the id of the colour picker's effect. Until the controller's list
        has been read again, nothing is saved on it. The list is read
        ``_RESTORE_SETTLE`` seconds after the restore, and again if need be,
        and the call returns once it has been, which takes ten to twenty
        seconds. What the controller then holds is the backup's to say: the
        cloud does not tell what a backup has in it, so Home Assistant has
        nothing to hold the list against.

        Raises ServiceValidationError while the light is off and when the
        cloud holds no backup, and HomeAssistantError when the backup cannot
        be read, when the cloud refuses the restore or does not answer it, or
        when the controller's list cannot be read afterwards.
        """
        async with self._command_lock, self.coordinator.command_lock:
            if not self._attr_is_on:
                raise ServiceValidationError(
                    f"Turn the light on before restoring {self.entity_id}: a"
                    " controller that is off does not act on a command on its"
                    " own."
                )
            try:
                held = await self.coordinator.api.get_backup(self._device_id)
            except TrimlightApiError as err:
                raise HomeAssistantError(
                    f"Could not read the backup of {self.entity_id}: {err}"
                ) from err
            key = _backup_key(held)
            if key is None:
                raise ServiceValidationError(
                    f"Trimlight's cloud holds no backup of {self.entity_id} to"
                    " restore."
                )
            self.coordinator.leave_alone(self._device_id, _QUIET_LIMIT)
            read = False
            unanswered: TrimlightApiError | None = None
            try:
                await self._wait_until_ready()
                await self._wait_clear_of_commands()
                await self._wait_out_a_poll()
                sent_at = time.monotonic()
                try:
                    await self.coordinator.api.restore_backup(self._device_id, key)
                except TrimlightApiError as err:
                    if err.code is not None:
                        # Refused, so nothing reached the controller.
                        raise HomeAssistantError(
                            f"Failed to restore the backup of"
                            f" {self.entity_id}: {err}"
                        ) from err
                    unanswered = err
                self._forget_saved_effects(sent_at)
                self._ready_at = time.monotonic() + _DELETE_CLEARANCE
                for look in range(_DELETE_LOOKS):
                    await _pause(_RESTORE_SETTLE if look == 0 else _DELETE_CLEARANCE)
                    self.coordinator.leave_alone(self._device_id, 0.0)
                    if await self._read_report(sent_at + _RESTORE_SETTLE) is not None:
                        read = True
                        break
            finally:
                self.coordinator.leave_alone(self._device_id, 0.0)
            if not self._in_cooldown():
                self._sync_from_data()
            self.async_write_ha_state()
            if not read:
                raise HomeAssistantError(
                    f"Sent the restore to {self.entity_id}, but could not read"
                    " the controller's effects afterwards"
                    + (f" ({unanswered})" if unanswered is not None else "")
                    + ". Home Assistant reads them again with its next updates;"
                    " until then, nothing can be saved on the controller from"
                    " here."
                ) from unanswered
            if unanswered is not None:
                raise HomeAssistantError(
                    f"Trimlight's cloud did not answer the restore of"
                    f" {self.entity_id} ({unanswered}), so it may not have been"
                    " carried out. Check the patterns on the controller before"
                    " restoring again."
                ) from unanswered

    def _forget_saved_effects(self, restored_at: float) -> None:
        """Drop what Home Assistant kept about the controller's effects.

        After a restore, which gives the controller another list of effects,
        ids and all. What the strip shows is then for its next report to
        say, so the light's own record of it goes too, and so does the
        optimistic state of the last command.
        """
        self._unverified_restore = restored_at
        self._own_patterns.clear()
        self._own_saves.clear()
        self._names_in_doubt.clear()
        self._unverified_delete = None
        self._unverified_overlays = None
        self._color_effect_id = None
        self._active_effect_name = None
        self._remembered_effect_name = None
        self._reactivation_owed_since = None
        self._unconfirmed = None
        self._last_command_time = None

    async def async_get_backup(self) -> ServiceResponse:
        """Describe the backup Trimlight's cloud holds for this controller.

        The ``trimlight_edge.get_backup`` action, which answers with data and
        changes nothing. Unlike ``get_patterns``, it asks the cloud. The time
        comes as Home Assistant reads it from the backup's label (see
        ``backup.backup_time``), and the label as it is, for one that was
        written some other way.
        """
        try:
            held = await self.coordinator.api.get_backup(self._device_id)
        except TrimlightApiError as err:
            raise HomeAssistantError(
                f"Could not read the backup of {self.entity_id}: {err}"
            ) from err
        if _backup_key(held) is None:
            return {"backed_up": False, "time": None, "label": None}
        label = _backup_label_of(held)
        made = backup_time(label)
        return {
            "backed_up": True,
            "time": None if made is None else made.isoformat(),
            "label": label if isinstance(label, str) and label else None,
        }

    async def _async_turn_on(
        self, kwargs: dict[str, Any], *, again: _SentTurnOn | None = None
    ) -> None:
        """Turn on the light; ``again`` marks a second try at an earlier call.

        A second try is sent as a turn-on from off, since the controller has
        just reported that it is, and only if nothing has been sent to the
        light since the first.
        """
        effect_name: str | None = kwargs.get(ATTR_EFFECT)
        hs_color: tuple[float, float] | None = kwargs.get(ATTR_HS_COLOR)
        brightness: int | None = kwargs.get(ATTR_BRIGHTNESS)
        # What the show_pattern action asked for, as the preview endpoint
        # takes it. It names its own brightness, and comes with none of the
        # three above.
        pattern: dict[str, Any] | None = kwargs.get(_ATTR_PATTERN)
        # What the save_pattern action asked for: a pattern like that one,
        # and the name to save it under.
        saving: _PatternToSave | None = kwargs.get(_ATTR_SAVE)
        plain = (
            effect_name is None
            and hs_color is None
            and brightness is None
            and pattern is None
            and saving is None
        )

        _LOGGER.debug("turn_on on %s — kwargs: %s", self._log_id, kwargs)

        # Validate before the optimistic write so a bad effect name fails the
        # service call without flipping the entity on.
        effect: dict[str, Any] | None = None
        if effect_name is not None:
            effect = self._effect_by_name(effect_name)
            if effect is None or effect.get("id") is None:
                raise ServiceValidationError(
                    f"Effect '{effect_name}' not found on device"
                    f" {self._log_id}"
                )
            if hs_color is not None:
                _LOGGER.debug(
                    "Ignoring hs_color on %s: effect '%s' takes precedence",
                    self._log_id,
                    effect_name,
                )
                hs_color = None

        async with self._command_lock, self.coordinator.command_lock:
            if again is not None and self._unconfirmed is not again:
                # Something else has been sent to the light since: that is
                # what it should be doing now.
                return
            if saving is not None:
                # Refused here, before anything is sent or shown as changed,
                # when the pattern cannot be saved safely. Looked at again
                # when the save goes out, which can be many seconds from now.
                self._slot_for(saving.name, saving.pattern)
            elif brightness is not None or hs_color is not None:
                # A brightness and a colour are saved into an effect, by its
                # id, and after a delete that could not be checked, or a
                # restore, there is no telling whose an id is.
                in_doubt = self._ids_in_doubt()
                if in_doubt is not None:
                    raise ServiceValidationError(
                        f"{in_doubt} Try again in a minute."
                    )
            # Whether this is a real turn-on rather than a command to a light
            # that is already lit. Worked out inside the lock so it sees what a
            # command queued ahead of this one settled on, and before the
            # optimistic write below, which hides whether the light was off.
            # A light whose state is unknown counts as off, and so does an
            # "on" left behind moments ago by a turn-on that showed nothing.
            turning_on = (
                again is not None
                or not self._attr_is_on
                or self._reactivation_is_owed()
            )
            # A light its timer has lit is on, but the power-on below still
            # changes the controller's mode, from timer to manual.
            on_timer = not turning_on and self._on_its_timer()
            if (pattern is not None or saving is not None) and on_timer:
                # A pattern sent straight after the power-on that takes a
                # controller off its timer is a sequence nobody measured, and
                # that the timer has the strip lit is itself worked out from
                # the schedule. A pattern the controller does not show is not
                # sent again, either: it reports itself on all the same. So
                # the pattern goes out as to a light that is off, in the
                # order that was measured to work: the strip is told again
                # what it is showing, left the time it takes to come on, and
                # then sent the pattern. A pattern to save goes the same
                # way, for the same reasons: a controller that is dark after
                # all would not store it.
                turning_on = True
            # Whether the effect is re-activated best-effort, as for a plain
            # turn-on, rather than activated as the call's own request.
            resume = plain
            brightness_problem: str | None = None
            # An effect HA picked for a turn-on that asked for a brightness.
            picked: dict[str, Any] | None = None
            if (
                effect is None
                and hs_color is None
                and pattern is None
                and saving is None
            ):
                # A plain turn-on, or brightness alone: nothing says what the
                # strip should show, so work that out here.
                if (
                    brightness is not None
                    and self._active_effect_name == HA_COLOR_EFFECT_NAME
                    and self._known_effect() is not None
                ):
                    # The colour slot is re-saved from the colour HA holds
                    # rather than from the polled copy of the slot, which lags
                    # a colour change by up to one poll. Only while the slot
                    # exists, though: re-saving one deleted in the Trimlight
                    # app would create a new slot over whatever is showing.
                    hs_color = self._attr_hs_color or (0.0, 0.0)
                elif brightness is not None or turning_on:
                    effect, guessed = self._effect_to_resume(turning_on)
                    if brightness is not None and (effect is None or guessed):
                        if not turning_on:
                            raise ServiceValidationError(
                                self._unknown_effect_problem()
                            )
                        # Nothing to apply the brightness to, or only an
                        # effect HA picked: a brightness is saved into the
                        # effect, and the timer runs that same saved effect, so
                        # it is not written into one nobody chose. The light is
                        # off, though, so turn it on as a plain turn-on would,
                        # with the picked effect as it is saved, and report the
                        # brightness afterwards.
                        if effect is None:
                            brightness_problem = self._unknown_effect_problem()
                        else:
                            picked = effect
                        brightness = None
                        resume = True
                elif on_timer:
                    # A plain turn-on of a light its timer has lit. Leaving
                    # timer mode is a change of mode like a turn-on from off,
                    # so the strip is told again to show what it is showing.
                    # Only what the controller itself reports, though: nothing
                    # is picked for a light that is lit.
                    effect = self._effect_running_now()
                # Otherwise a plain turn-on of a light already on in manual
                # mode. It gets the power-on alone, as before: re-activating
                # the effect HA remembers could replace a pattern started from
                # the Trimlight app, restart an animation, or undo a brightness
                # set outside HA.

            snapshot = self._state_snapshot()

            # Optimistic update — holds for _COMMAND_COOLDOWN seconds. Only
            # the attributes the taken branch actually sends are written, so
            # HA never shows values the device was never asked to apply.
            self._last_command_time = time.monotonic()
            self._attr_is_on = True
            if brightness is not None:
                self._attr_brightness = brightness
            if hs_color is not None:
                self._attr_hs_color = hs_color
            if pattern is not None:
                self._attr_brightness = pattern["brightness"]
            if saving is not None:
                self._attr_brightness = saving.pattern["brightness"]
            self.async_write_ha_state()

            powered = False
            resumed = False
            shown = False
            # Whether a pattern to save got as far as being saved, and what
            # stopped it if it was no longer safe to when its turn came.
            saved = False
            save_problem: str | None = None
            # Whether the controller had come on, and been left the time it
            # needs, before the last commands went out. If not, it is the
            # last command that brings it on, and the time comes after.
            settled = False
            self._unconfirmed = None
            if turning_on:
                # A request for a report in the middle of a turn-on from off
                # leaves the strip dark, so the poll stays away until it is
                # over.
                self.coordinator.leave_alone(self._device_id, _QUIET_LIMIT)
            try:
                await self._wait_until_ready()
                if turning_on:
                    await self._wait_for_clearance()
                # Always power on first, even when HA already believes the
                # light is on. That belief comes from a poll up to 30s old, or
                # from optimistic state, so trusting it meant a plain turn_on
                # could send nothing at all. It must come first: a switch to
                # MANUAL makes the device fall back to whatever it has
                # persisted, which would override an effect or colour activated
                # beforehand.
                await self._power_on()
                powered = True
                # A turn-on then ends by activating an effect. Switching to
                # MANUAL is not enough on its own: a controller that is off
                # and has been polled loses the first command it is sent, so
                # the power-on is the one that goes missing and the effect
                # command is what lights the strip.
                if resume:
                    if effect is not None:
                        resumed = True
                        shown = await self._resume(effect)
                    if turning_on and not shown:
                        # Nothing to show, or the effect command did not go
                        # through. A second power-on then stands in for it:
                        # if the first was lost, this is the one the
                        # controller acts on.
                        await self._power_on()
                elif effect is not None:
                    if turning_on and (
                        brightness is not None
                        or self._off_may_have_been_swallowed()
                    ):
                        await self._wake_with(effect["id"])
                        settled = True
                    await self._activate_effect(effect, brightness)
                    shown = True
                elif hs_color is not None:
                    # What a plain turn-on would show, if there is anything:
                    # the strip comes on as it last was, then takes the colour.
                    wake = (
                        self._effect_to_resume(True, quiet=True)[0]
                        if turning_on
                        else None
                    )
                    if wake is not None:
                        try:
                            await self._wake_with(wake["id"])
                        except TrimlightAuthError:
                            raise
                        except TrimlightApiError as err:
                            if err.code is None:
                                # No answer from the cloud, so no telling
                                # what reached the controller.
                                raise
                            # The cloud refused it: an effect deleted in the
                            # Trimlight app since the last poll, say. The
                            # colour does not depend on it, so carry on as
                            # when there is nothing to bring the strip on
                            # with.
                            _LOGGER.debug(
                                "Could not bring %s on with '%s' ahead of its"
                                " colour: %s",
                                self._log_id,
                                wake.get("name"),
                                err,
                            )
                            wake = None
                        else:
                            settled = True
                    await self._set_color(
                        hs_color,
                        brightness
                        if brightness is not None
                        else self._attr_brightness,
                        # With nothing to bring the strip on with first, the
                        # save is the command the controller acts on, and the
                        # one that shows the colour has to wait its turn.
                        settle_before_view=turning_on and wake is None,
                    )
                    shown = True
                elif pattern is not None:
                    if turning_on:
                        # A controller that is off does not show a pattern,
                        # so the strip is lit first.
                        await self._bring_on_ahead_of_pattern()
                        settled = True
                    await self._show_pattern(pattern)
                    shown = True
                elif saving is not None:
                    if turning_on:
                        # Only a controller that is on is known to store what
                        # it is sent, so the strip is lit first, as for a
                        # pattern.
                        await self._bring_on_ahead_of_pattern()
                        settled = True
                    try:
                        slot = self._slot_for(saving.name, saving.pattern)
                    except ServiceValidationError as err:
                        # The list has changed while the strip came on.
                        save_problem = str(err)
                    else:
                        saved_effect = await self._save_pattern(saving, slot)
                        saved = True
                        # Saving does not repaint the strip, and this is
                        # what makes the pattern the effect that is showing.
                        await self._activate_effect(saved_effect)
                        shown = True
            except TrimlightApiError as err:
                self._restore_snapshot(snapshot)
                # A power-on that failed in transit (no answer from the cloud,
                # so no result code) may still have reached the controller.
                if turning_on and (powered or err.code is None):
                    self._owe_reactivation()
                if saved:
                    raise HomeAssistantError(
                        f"Saved '{saving.name}' on {self.entity_id}, but could"
                        f" not show it: {err}"
                    ) from err
                if saving is not None:
                    failed_to = "save the pattern on"
                elif pattern is not None:
                    failed_to = "show the pattern on"
                else:
                    failed_to = "turn on"
                raise HomeAssistantError(
                    f"Failed to {failed_to} {self.entity_id}: {err}"
                ) from err
            finally:
                if turning_on:
                    self.coordinator.leave_alone(
                        self._device_id, _QUIET_AFTER_TURN_ON
                    )
                    if powered and not settled:
                        # Still coming on: whatever is sent next has to wait.
                        self._ready_at = time.monotonic() + _WAKE_SETTLE

            # The commands above can take a while to go out, and it is from
            # the last of them that polled data is behind HA's own.
            self._last_command_time = time.monotonic()
            self._off_sent_while_off = None
            self._unconfirmed = _SentTurnOn(
                dict(kwargs), self._last_command_time, again is not None
            )

            if not shown and (turning_on or resumed):
                # The controller was powered on from off without the strip
                # being told what to show, or a re-activation was tried and
                # did not take. HA shows the light on all the same, so leave a
                # note for the next turn-on. Not when a light its timer has lit
                # simply had nothing HA could name: nothing is picked for a
                # lit light, on a second turn-on either.
                self._owe_reactivation()

            if picked is not None:
                brightness_problem = self._picked_effect_problem(picked, shown)

            if save_problem is not None:
                # The light is on, as after any command that landed, and HA
                # holds that. Only the pattern was not saved, which the call
                # reports.
                self.async_write_ha_state()
                raise HomeAssistantError(save_problem)

            if brightness_problem is not None:
                # The power-on landed, so the light is on, and HA holds that
                # like after any other command that landed: a poll that has not
                # caught up yet must not show it off again. Publish what it now
                # shows; only the brightness asked for was not applied, which
                # the call reports.
                self.async_write_ha_state()
                raise HomeAssistantError(
                    f"Turned on {self.entity_id}, but could not set its"
                    f" brightness. {brightness_problem}"
                )

            # Republish state: the command helpers update _active_effect_name
            # after the optimistic write above, so without this the effect
            # shown in HA lags one selection behind until the next poll.
            self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the light.

        Raises HomeAssistantError when the cloud command fails, after rolling
        back the optimistic state.
        """
        # A second try at a turn-on that is waiting its turn, or going out,
        # is no longer wanted. Left to finish, it would light the strip for
        # the seconds this command then has to wait behind it.
        if self._retry_task is not None:
            self._retry_task.cancel()
        async with self._command_lock, self.coordinator.command_lock:
            snapshot = self._state_snapshot()
            self._last_command_time = time.monotonic()
            self._attr_is_on = False
            # Whatever was last sent, off is what the light should be now.
            self._unconfirmed = None
            self.async_write_ha_state()
            # Whether the controller, when last asked, was off already.
            reported_off = self._resolve_is_on(self._data) is not True

            try:
                # A controller still coming on from off would drop this.
                await self._wait_until_ready()
                await self.coordinator.api.set_switch_state(
                    self._device_id, SWITCH_STATE_OFF
                )
            except TrimlightApiError as err:
                self._restore_snapshot(snapshot)
                raise HomeAssistantError(
                    f"Failed to turn off {self.entity_id}: {err}"
                ) from err
            self._last_command_time = time.monotonic()
            self._off_sent_while_off = (
                self._last_command_time if reported_off else None
            )

    # ------------------------------------------------------------------ #
    # Internal command helpers                                             #
    # ------------------------------------------------------------------ #

    async def _wait_until_ready(self) -> None:
        """Wait out what is left of the time a controller needs to come on.

        A controller coming on from off drops what it is sent for a few
        seconds, so a command that follows a turn-on closely (a brightness or
        an effect picked right after the toggle, or switching off again) is
        held back until it will be acted on.
        """
        if self._ready_at is None:
            return
        remaining = self._ready_at - time.monotonic()
        if remaining > 0:
            await _pause(remaining)
        # Only now: a call cancelled while it waits leaves the rest of the
        # wait to whatever is sent next.
        self._ready_at = None

    async def _wait_clear_of_commands(self) -> None:
        """Wait until the last command HA sent is ``_DELETE_CLEARANCE`` behind.

        For a delete, which was only ever measured that far from the command
        before it.
        """
        sent = self._last_command_time
        if sent is None:
            return
        remaining = _DELETE_CLEARANCE - (time.monotonic() - sent)
        if remaining > 0:
            await _pause(remaining)

    def _off_may_have_been_swallowed(self) -> bool:
        """Return True if a turn-off may be the command the controller ignored.

        A controller that is off does nothing with the first command it gets
        after a request to report, and acts on the next. Home Assistant
        counts on that first one being its power-on, with the effect command
        as the one that lights the strip. A turn-off sent to a controller
        that was off already takes that place instead: the power-on is then
        acted on, the strip comes on with what it last showed, and the effect
        command falls in the seconds the controller takes nothing. So after
        such a turn-off the effect is sent again once the controller has come
        on. A request to report since then starts the controller over, and
        things are as usual.

        This follows from what was measured for the other commands. A
        turn-off sent first was not among the sequences tried; if it does not
        count, the effect is shown twice, which was measured to be harmless.
        """
        sent = self._off_sent_while_off
        if sent is None:
            return False
        since = self.coordinator.seconds_since_asked(self._device_id)
        return since is not None and time.monotonic() - sent < since

    async def _wait_for_clearance(self) -> None:
        """Wait until the controller was last asked to report long enough ago.

        A controller that is off loses the commands sent in the seconds after
        such a request, and every poll makes one. Looked at again after each
        wait: a poll that was only starting had not made its request yet, and
        the time counts from when it has. New polls are kept away meanwhile.
        Only so many looks, so that a poll stuck on a cloud that does not
        answer cannot hold a turn-on back for good.
        """
        for _ in range(_CLEARANCE_LOOKS):
            since = self.coordinator.seconds_since_asked(self._device_id)
            if since is None or since >= _REPORT_CLEARANCE:
                return
            await _pause(_REPORT_CLEARANCE - since)

    async def _wake_with(self, effect_id: Any) -> None:
        """Bring a controller on from off far enough to take a save or a pattern.

        For a turn-on that has to save something (a brightness, a colour)
        before showing it, or that ends with a pattern. Sent straight after
        the power-on, the save or the pattern is the one command the
        controller acts on and the strip stays dark. So the strip is first
        brought on showing ``effect_id``, as a plain turn-on does it, and left
        to come on. The power-on is then sent again ahead of what follows, as
        it is ahead of every command: that is the order that was measured to
        work.
        """
        await self.coordinator.api.view_effect(self._device_id, effect_id)
        await _pause(_WAKE_SETTLE)
        await self._power_on()

    async def _bring_on_ahead_of_pattern(self) -> None:
        """Bring a controller on from off far enough to show a pattern.

        Or to store one: a pattern that is to be saved is sent to a strip
        brought on the same way.

        Sent straight after the power-on, a pattern is the one command the
        controller acts on: it takes the pattern as its current effect and
        the strip stays dark, in 3 of 3 tries. So the strip is first brought
        on showing what a plain turn-on would show and left to come on, and
        the power-on is sent again ahead of the pattern, as it is ahead of
        every command: lit and showing the pattern in 3 of 3.

        With nothing to bring it on with, a second power-on stands in for the
        effect. It is then the command the controller acts on, and the strip
        comes on with what it last showed: 2 of 2.
        """
        wake = self._effect_to_resume(True, quiet=True)[0]
        if wake is not None and self._saved_but_not_listed(wake.get("id")):
            # A pattern Home Assistant saved moments ago, which the
            # controller's own list has yet to bear out. The cloud answers a
            # save with success, and an id, whether or not the controller
            # stored anything, and an effect it does not have lights nothing:
            # the second try at saving a pattern the controller did not take
            # would wake the strip with that very pattern.
            wake = None
        if wake is not None:
            try:
                await self._wake_with(wake["id"])
            except TrimlightAuthError:
                raise
            except TrimlightApiError as err:
                if err.code is None:
                    # No answer from the cloud, so no telling what reached
                    # the controller.
                    raise
                # The cloud refused it: an effect deleted in the Trimlight
                # app since the last poll, say. The pattern does not depend
                # on it, so carry on as when there is nothing to bring the
                # strip on with.
                _LOGGER.debug(
                    "Could not bring %s on with '%s' ahead of its pattern: %s",
                    self._log_id,
                    wake.get("name"),
                    err,
                )
            else:
                return
        await self._power_on()
        await _pause(_WAKE_SETTLE)
        await self._power_on()

    async def _show_pattern(self, pattern: dict[str, Any]) -> None:
        """Show a pattern on a strip that is lit, without saving it.

        The pattern is not one of the saved effects, so the light has no
        effect to name while it shows. The effect it had is kept as the one
        to bring back when the light is next turned on from off. The colour
        the light holds is left as it is, as for any effect: a poll takes it
        from the strip if the pattern is a single colour.
        """
        await self.coordinator.api.preview_effect(self._device_id, pattern)
        if self._active_effect_name is not None:
            self._remembered_effect_name = self._active_effect_name
            self._active_effect_name = None
        self._reactivation_owed_since = None

    async def _save_pattern(
        self, saving: _PatternToSave, effect_id: Any
    ) -> dict[str, Any]:
        """Save a pattern as an effect on a strip that is lit; return the effect.

        ``effect_id`` is the id ``_slot_for`` gave: that of the effect the
        pattern takes the place of, or -1 for a new one.

        The effect is kept as HA's own record of what the controller now
        stores under that id (see ``_own_patterns``), which is what puts it
        in the effect list at once and has the next save of that name find
        it.

        A new effect is saved once and never again blind. When the cloud
        gives no answer, or none with an id, there is no telling whether the
        controller now has the effect, and a second one of that name must not
        follow it. So its name stays unusable for new effects until the
        controller's list has had time to show which it is.
        """
        payload = {"id": effect_id, "name": saving.name, **as_saved(saving.pattern)}
        is_new = effect_id == -1
        try:
            result = await self.coordinator.api.save_effect(self._device_id, payload)
        except TrimlightApiError as err:
            if is_new and err.code is None:
                self._doubt_name(saving.name)
            raise
        saved_id = (result or {}).get("id", effect_id)
        if saved_id is None or saved_id == -1:
            # id 0 is accepted: only a missing id or the create sentinel is
            # invalid.
            if is_new:
                self._doubt_name(saving.name)
            raise TrimlightApiError(f"save_effect returned invalid id: {saved_id}")
        effect = {**payload, "id": saved_id}
        self._own_patterns[saved_id] = _OwnPattern(
            saving.name, effect, time.monotonic()
        )
        self._note_own_save(saving.pattern["brightness"], saved_id)
        if saved_id == self._color_effect_id:
            # The id HA held for the colour picker's effect is this
            # pattern's now: that effect was deleted in the Trimlight app,
            # and the controller has given its id out again. The next colour
            # must not be saved over the pattern.
            self._color_effect_id = None
        return effect

    async def _activate_effect(
        self, effect: dict[str, Any], brightness: int | None = None
    ) -> None:
        """Activate a saved effect, optionally with a new brightness.

        view_effect repaints the strip but can't change brightness, so a
        requested brightness re-saves the effect first. It is re-saved even
        when the effect dict already shows that brightness: the dict comes
        from the last poll, so after an earlier brightness change it is stale
        and can't tell whether the device really has the requested value.
        The save payload is rebuilt from the known effect fields rather than
        echoing the whole detail dict back at the API. Built-in effects must
        carry their ``pixelLen``/``reverse`` the same way custom effects
        carry ``pixels``: the cloud rejects a built-in save without
        ``pixelLen``. The category is derived from that shape rather than
        echoed from the device, which hasn't always reported the numbering
        the cloud accepts.
        """
        api = self.coordinator.api
        effect_id = effect["id"]
        if brightness is not None:
            payload = {
                key: effect[key] for key in _EFFECT_SAVE_KEYS if key in effect
            }
            category = _effect_category(effect)
            if category is not None:
                payload["category"] = category
            payload["brightness"] = brightness
            result = await api.save_effect(self._device_id, payload)
            saved_id = (result or {}).get("id", effect_id)
            self._note_own_save(brightness, effect_id, saved_id)
            effect_id = saved_id
        await api.view_effect(self._device_id, effect_id)
        self._active_effect_name = effect.get("name")
        self._reactivation_owed_since = None
        if brightness is None:
            # A controller adopts the effect's own stored brightness when the
            # effect is activated, measured once both the cloud shadow and the
            # entity had settled. Publish it now: otherwise the slider shows
            # the previous value until the optimistic window expires and a poll
            # lands, up to about 90s. A wrong guess self-corrects on that poll,
            # since the brightness otherwise comes from currentEffect.
            #
            # The stored value is the one HA itself last saved while that is
            # newer than the polled list. The list lags a save, so right after
            # a brightness change it still holds the old value, and publishing
            # that would show, and later re-send, a brightness the user had
            # already changed.
            own = self._own_save(effect_id)
            stored = own.brightness if own is not None else effect.get("brightness")
            if isinstance(stored, int):
                self._attr_brightness = stored

    async def _resume(self, effect: dict[str, Any]) -> bool:
        """Re-activate ``effect`` after a plain power-on; return whether it took.

        Best-effort. A refusal or a timeout here must not by itself fail the
        turn-on: an effect deleted in the Trimlight app since the last poll,
        or a cloud that cannot read the controller's data, would otherwise
        break turning on altogether. When the light was off, the caller sends
        the power-on once more in its place, which a controller acts on and
        then shows what it last did.

        Rejected credentials are not a detail to log, though: they fail the
        call, as they would at any other step.
        """
        try:
            await self._activate_effect(effect)
        except TrimlightAuthError:
            raise
        except TrimlightApiError as err:
            _LOGGER.warning(
                "Turned on %s, but could not re-activate '%s': %s. If the"
                " lights stayed dark, turn them off and on again, or pick an"
                " effect or a colour",
                self._log_id,
                effect.get("name"),
                err,
            )
            return False
        return True

    def _unknown_effect_problem(self) -> str:
        """Explain why a brightness-only command has nothing to apply to.

        A brightness is saved into an effect, so without a saved effect that
        HA knows the strip is showing there is nothing to save it into.
        """
        data = self._data
        if "effects" not in data or (
            data.get("currentEffect") is None and not self._effects
        ):
            # Includes an effects list that has not loaded at all, which says
            # nothing about whether the effect HA remembers still exists.
            return (
                "Home Assistant does not know what this light is showing yet."
                " Wait for the next update, or pick an effect or a colour."
            )
        name = self._active_effect_name
        if name is not None:
            return (
                f"The effect '{name}' is no longer saved on the controller, so"
                " there is nothing to apply the brightness to. Pick an effect"
                " or a colour first."
            )
        return (
            "Home Assistant cannot tell which effect this light is running, so"
            " there is nothing to apply the brightness to. Pick an effect or a"
            " colour first."
        )

    def _picked_effect_problem(self, effect: dict[str, Any], shown: bool) -> str:
        """Explain why a brightness was not applied to an effect HA picked."""
        name = effect.get("name")
        if not shown:
            return (
                "Home Assistant did not know which effect this light was last"
                f" showing, and could not show '{name}' in its place either."
                " If the lights stayed dark, turn them off and on again, or"
                " pick an effect or a colour."
            )
        return (
            "Home Assistant did not know which effect this light was last"
            f" showing, so it turned it on with '{name}' and left the"
            " brightness that effect is saved with alone. Set the brightness"
            " again to change it."
        )

    async def _set_color(
        self,
        hs: tuple[float, float],
        brightness: int,
        *,
        settle_before_view: bool = False,
    ) -> None:
        """Save a solid-color effect on the device, then activate it.

        ``settle_before_view`` is for a controller coming on from off with the
        save as the first thing it acts on: it takes nothing else for a few
        seconds, so the activation waits for it.

        The "HA Color" slot is reused from the cached id, else looked up by
        name in the device's effects list, else created — but never blind:
        while the effects list has never loaded there's no telling whether a
        slot already exists, and a duplicate would be worse than a failed
        command (see the check below).
        """
        api = self.coordinator.api
        color_int = _hs_to_api_color(hs)
        pixels = _build_solid_color_pixels(color_int)

        # Reuse cached "HA Color" slot or find it in the effects list.
        if self._color_effect_id is None:
            existing = self._effect_by_name(HA_COLOR_EFFECT_NAME)
            if existing and existing.get("id") is not None:
                self._color_effect_id = existing["id"]

        effect_id = (
            self._color_effect_id if self._color_effect_id is not None else -1
        )
        if effect_id == -1 and "effects" not in self._data:
            # The detail fetch has never succeeded for this device (e.g. the
            # cloud can't parse its stored data), so there's no way to tell
            # whether a color slot already exists. Creating one blind could
            # leave duplicate effects on the controller, which users report
            # is itself one of the things that breaks the cloud's parsing.
            raise TrimlightApiError(
                f"the effect list for device {self._log_id} has not loaded,"
                f" so the '{HA_COLOR_EFFECT_NAME}' effect can't be created"
                " safely"
            )

        try:
            result = await api.save_effect(
                self._device_id,
                {
                    "id": effect_id,
                    "name": HA_COLOR_EFFECT_NAME,
                    "category": EFFECT_CATEGORY_CUSTOM,
                    "mode": EFFECT_MODE_STATIC,
                    "speed": 127,
                    "brightness": brightness,
                    "pixels": pixels,
                },
            )
        except TrimlightApiError as err:
            # The cached slot may be stale (e.g. the effect was deleted in the
            # Trimlight app), so drop it and let the next attempt re-resolve by
            # name or create one. Only when the cloud actually answered,
            # though: a timeout or a dropped connection says nothing about
            # whether the slot still exists, and forgetting it there makes the
            # retry create a second "HA Color" effect — the duplicate-name
            # condition that breaks the cloud's parsing.
            if err.code is not None:
                self._color_effect_id = None
            raise

        saved_id = (result or {}).get("id", effect_id)
        if saved_id is None or saved_id == -1:
            # id 0 is accepted: only a missing id or the create sentinel is
            # invalid.
            raise TrimlightApiError(
                f"save_effect returned invalid id: {saved_id}"
            )
        self._color_effect_id = saved_id
        self._note_own_save(brightness, saved_id)

        # Always re-activate the slot after saving. Re-saving the "HA Color"
        # effect updates the stored values but does not make the controller
        # repaint the running pattern — only view_effect does. The slot id
        # stays cached if this view fails: the successful save just proved
        # the slot is valid.
        if settle_before_view:
            await _pause(_WAKE_SETTLE)
        await api.view_effect(self._device_id, saved_id)
        self._active_effect_name = HA_COLOR_EFFECT_NAME
        self._attr_hs_color = hs
        self._reactivation_owed_since = None

    async def _power_on(self) -> None:
        """Power the device on (manual mode).

        Activating an effect via view_effect/save_effect does not update the
        device's persisted switchState, so it must be set explicitly here or
        the device keeps reporting itself as off.

        This alone is not a turn-on. The API documents it only as setting the
        switch state (section 5) and says nothing about what the controller
        then displays; showing a saved effect is a command of its own, "Check
        out effect" (section 13, view_effect here). And a controller that is
        off, once it has been polled, does nothing with the first command it
        is sent, with the cloud answering success all the same: measured, a
        power-on on its own lit the strip in 0 of 18 tries. A turn-on of a
        light that was off therefore follows this with a view_effect whenever
        it knows what to show, and that is the command that lights the strip.
        """
        await self.coordinator.api.set_switch_state(
            self._device_id, SWITCH_STATE_MANUAL
        )
