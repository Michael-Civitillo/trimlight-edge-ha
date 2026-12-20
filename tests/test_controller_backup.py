"""Tests for the time a controller's backup is labelled with."""

from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from homeassistant.util import dt as dt_util

from custom_components.trimlight_edge.controller_backup import (
    FALLBACK_TIME_ZONE,
    backup_label,
    backup_time,
    same_backup_time,
)

# Got the way async_create_backup gets it, outside the event loop.
_EASTERN = dt_util.get_time_zone(FALLBACK_TIME_ZONE)


@pytest.fixture
def zone():
    """Set Home Assistant's time zone for one test, and put it back after."""
    before = dt_util.DEFAULT_TIME_ZONE

    def set_zone(name):
        dt_util.set_default_time_zone(dt_util.get_time_zone(name))

    yield set_zone
    dt_util.set_default_time_zone(before)


@pytest.mark.parametrize(
    ("name", "moment", "label"),
    [
        # Home Assistant's own zone, when it is one the API lists.
        ("America/Chicago", datetime(2026, 12, 19, 18, 30, 5, tzinfo=UTC),
         "2026-12-19 12:30:05 CST"),
        ("America/Chicago", datetime(2026, 7, 4, 2, 0, 0, tzinfo=UTC),
         "2026-07-03 21:00:00 CDT"),
        ("Pacific/Honolulu", datetime(2026, 12, 19, 18, 30, 5, tzinfo=UTC),
         "2026-12-19 08:30:05 HST"),
        ("America/Phoenix", datetime(2026, 7, 4, 2, 0, 0, tzinfo=UTC),
         "2026-07-03 19:00:00 MST"),
        # Any other zone: the same moment in US Eastern time.
        ("Europe/London", datetime(2026, 12, 19, 18, 30, 5, tzinfo=UTC),
         "2026-12-19 13:30:05 EST"),
        ("Europe/London", datetime(2026, 7, 4, 2, 0, 0, tzinfo=UTC),
         "2026-07-03 22:00:00 EDT"),
        # China Standard Time is called "CST" as well, eight hours ahead.
        ("Asia/Shanghai", datetime(2026, 12, 19, 18, 30, 5, tzinfo=UTC),
         "2026-12-19 13:30:05 EST"),
        ("UTC", datetime(2026, 12, 19, 18, 30, 5, tzinfo=UTC),
         "2026-12-19 13:30:05 EST"),
    ],
)
def test_backup_label(zone, name, moment, label):
    zone(name)
    assert backup_label(moment, _EASTERN) == label
    # Read back, it is the same moment.
    assert backup_time(label) == moment


def test_backup_label_without_a_time_zone_database(zone):
    """Eastern standard time all year: in July as well, the same moment."""
    zone("Europe/London")
    moment = datetime(2026, 7, 4, 2, 0, 0, tzinfo=UTC)
    label = backup_label(moment, None)
    assert label == "2026-07-03 21:00:00 EST"
    assert backup_time(label) == moment
    # A zone the API lists needs no database.
    zone("America/Chicago")
    assert backup_label(moment, None) == "2026-07-03 21:00:00 CDT"


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("2026-12-19 12:30:05 CST",
         datetime(2026, 12, 19, 12, 30, 5, tzinfo=timezone(timedelta(hours=-6)))),
        (" 2026-12-19 12:30:05 EDT ",
         datetime(2026, 12, 19, 12, 30, 5, tzinfo=timezone(timedelta(hours=-4)))),
        ("2026-02-30 10:00:00 EST", None),
        ("2026-12-19 12:30:05 GMT", None),
        ("19/12/2026 12:30", None),
        ("", None),
        (None, None),
        (1734600000, None),
    ],
)
def test_backup_time(label, expected):
    assert backup_time(label) == expected


def test_same_backup_time_compares_moments():
    assert same_backup_time("2026-12-19 13:30:05 EST", "2026-12-19 12:30:05 CST")
    assert not same_backup_time("2026-12-19 13:30:05 EST", "2026-12-19 13:30:05 CST")
    # A label of some other form matches only itself.
    assert same_backup_time("19/12/2026 12:30", "19/12/2026 12:30")
    assert not same_backup_time("19/12/2026 12:30", "19/12/2026 12:31")
    assert not same_backup_time(None, None)


def test_module_is_not_taken_for_a_backup_platform():
    """Home Assistant loads backup.py from every integration as a backup platform."""
    folder = Path(__file__).parent.parent / "custom_components" / "trimlight_edge"
    assert (folder / "controller_backup.py").is_file()
    assert not (folder / "backup.py").exists()
