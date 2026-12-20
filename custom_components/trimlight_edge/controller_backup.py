"""The time a controller's backup is labelled with, as Trimlight's cloud takes it.

The cloud keeps one backup of each controller (API docs sections 28 to 30),
labelled with the time it was made. The API takes that time written
"yyyy-MM-dd HH:mm:ss" and followed by the name of a time zone, from a list of
American ones. Home Assistant's own zone is used when it is one of them; any
other time is given in US Eastern time instead, which is the same moment
under another name. The label is read back the same way, so that Home
Assistant can show the time in its own zone whichever one the label is in.

Not called backup.py: Home Assistant loads a module of that name from every
integration as a platform of its own backups.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any

from homeassistant.util import dt as dt_util

# The time zones the API lists for a backup's time, with their offsets from
# UTC in hours.
BACKUP_TIME_ZONES = {
    "HST": -10,
    "HDT": -9,
    "AKST": -9,
    "AKDT": -8,
    "PST": -8,
    "PDT": -7,
    "MST": -7,
    "MDT": -6,
    "CST": -6,
    "CDT": -5,
    "EST": -5,
    "EDT": -4,
}

# Where a backup's time is given when Home Assistant's zone is not listed.
FALLBACK_TIME_ZONE = "America/New_York"

# Its standard time, for when there is no time zone database to read it from.
_EASTERN_STANDARD = timezone(timedelta(hours=BACKUP_TIME_ZONES["EST"]), "EST")

_LABEL = re.compile(r"(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2}) ([A-Z]{3,4})")


def _is_listed(moment: datetime) -> bool:
    """Return whether a time is in one of the listed zones, by name and offset.

    By offset as well: "CST" is also the name of China's standard time, at
    eight hours ahead of UTC rather than six behind.
    """
    name = moment.tzname()
    return (
        name in BACKUP_TIME_ZONES
        and moment.utcoffset() == timedelta(hours=BACKUP_TIME_ZONES[name])
    )


def backup_label(now: datetime, eastern: tzinfo | None) -> str:
    """Return the label for a backup made at ``now``, as the API takes it.

    ``eastern`` is ``FALLBACK_TIME_ZONE``, for when Home Assistant's own zone
    is not listed: getting it can read the time zone database, so the caller
    gets it outside the event loop, with ``dt_util.async_get_time_zone``.
    None, when there is no database, gives Eastern standard time all year,
    which is still the same moment.
    """
    moment = dt_util.as_local(now)
    if not _is_listed(moment):
        moment = now.astimezone(eastern or _EASTERN_STANDARD)
    return f"{moment:%Y-%m-%d %H:%M:%S} {moment.tzname()}"


def backup_time(label: Any) -> datetime | None:
    """Return the time a backup's label gives, or None if it is not one of ours.

    The Trimlight app may label a backup some other way, and the label is
    then only shown as it is.
    """
    if not isinstance(label, str):
        return None
    match = _LABEL.fullmatch(label.strip())
    if match is None or match.group(7) not in BACKUP_TIME_ZONES:
        return None
    offset = timezone(timedelta(hours=BACKUP_TIME_ZONES[match.group(7)]))
    try:
        return datetime(*(int(part) for part in match.groups()[:6]), tzinfo=offset)
    except ValueError:
        return None


def same_backup_time(label: Any, other: Any) -> bool:
    """Return whether two labels give the same time, however each is written."""
    if label == other:
        return isinstance(label, str)
    first, second = backup_time(label), backup_time(other)
    return first is not None and first == second
