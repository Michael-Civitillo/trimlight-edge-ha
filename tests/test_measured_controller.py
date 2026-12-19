"""Whole turn-ons, played against a controller that behaves as one was measured to.

``scripts/trimlight_lab.py`` ran for eight hours against a real Trimlight Edge
controller (firmware 1.17.75) and recorded what it did with each sequence of
commands. ``_Controller`` below does the same things and nothing it was not
seen to do: where the run did not try something, it takes the outcome that is
worse for Home Assistant, and notes it under ``untried``.

``scripts/trimlight_preview_probe.py`` later measured, on the same controller,
what it does with a pattern sent through the preview endpoint, which is what
the ``show_pattern`` action sends. The controller below does that as well.

The actions the pattern designer is built on (``save_pattern``,
``delete_pattern``) send nothing that was measured as such. The controller
takes a save the way it was seen to take the saves of a brightness, and a
delete the way the lab's own tidying up was seen to go; anything else about
them goes under ``untried``.

The first tests hold it against the runs' own records. The rest set the whole
integration up against it (API client, poll, light) on a clock that moves
only when everything is waiting, and turn the light on at every point of the
poll cycle, because where a turn-on falls between two polls is what decided
whether the real controller took it.
"""

from __future__ import annotations

import asyncio
import contextlib
import heapq
import itertools
import logging
import time as real_time
from typing import Any

import pytest
from homeassistant.components.light import ATTR_BRIGHTNESS, ATTR_EFFECT, ATTR_HS_COLOR
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.exceptions import HomeAssistantError
from unittest.mock import patch

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.trimlight_edge.const import (
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    DOMAIN,
    HA_COLOR_EFFECT_NAME,
    SERVICE_DELETE_PATTERN,
    SERVICE_GET_PATTERNS,
    SERVICE_SAVE_PATTERN,
    SERVICE_SHOW_PATTERN,
    UPDATE_INTERVAL,
)

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

DEVICE_ID = "device_measured"
ENTITY_ID = "light.front_house"

# --------------------------------------------------------------------------- #
# What the run measured, in seconds. "Sent" is when a request left, "answered" #
# when the cloud's answer to it arrived, about 0.31 s later.                   #
# --------------------------------------------------------------------------- #

# How long the cloud took to answer a request.
ANSWER_TAKES = 0.31
# A controller that is off loses what it is sent after a request to report.
# A power-on sent 1.7 s after the request was answered was lost 41 times of
# 41. A command sent 5.0 s after it was the one the controller then did
# nothing with, so the loss is taken to last right up to there.
LOST_FOR = 5.0
# The turn-ons that worked were sent this long after a request to report was
# answered. Nothing was tried between 5.0 s and this.
PROVEN_CLEAR = 8.68
# After the command a controller that is off acts on, it takes no other for a
# while. One sent 0.3 s after that command was answered was dropped 22 times
# of 22, and one sent 3.0 s after it 2 times of 2. One sent 5.0 s after it was
# acted on 11 times of 11.
DEAF_FOR = 5.0
# The turn-ons that worked were not asked to report until 3.0 s after their
# last command was answered. Sooner was never tried.
UNDISTURBED_FOR = 3.0
# A report asked for 3.0 s after the strip was brought on still said "off".
# Asked for 8.0 s after it, it said "on", 38 times of 38.
REPORTS_ON_AFTER = 8.0
# The detail read 1.0 s after a request to report was answered held the new
# report every time. Read 0.4 s after it, it still held the one before.
REPORT_TAKES = 1.0
# A save made while the controller was off was not in the effect list of a
# report asked for 3.6 s later, and was in the one asked for 8.6 s later.
LISTED_AFTER = 8.0
# A pattern sent 7.6 s after the command that brought the strip on from off
# was answered showed, 5 times of 5. Sooner was never tried.
PATTERN_SHOWN_AFTER = 7.6
# The deletes that were carried out were the lab's own tidying up: sent to a
# controller that was on, 5.0 s or more after the command before them was
# answered, with nothing sent for 5.0 s after, a request to report included.
# Closer together was only seen to fail: of two deletes 1.3 s apart, both
# answered with success, the second was not carried out.
DELETE_CLEAR = 5.0


def _custom_effect(effect_id: int, name: str, colours: list[int], brightness: int):
    """A saved custom effect as a controller lists it."""
    return {
        "id": effect_id,
        "name": name,
        "category": 1,
        "mode": 0,
        "speed": 127,
        "brightness": brightness,
        "pixels": [
            *[
                {"index": i, "count": 1, "color": colour, "disable": False}
                for i, colour in enumerate(colours)
            ],
            *[
                {"index": i, "count": 0, "color": 0, "disable": False}
                for i in range(len(colours), 30)
            ],
        ],
    }


NEW_YEAR = _custom_effect(1, "NEW YEAR", [0xDD6414], 171)
VALENTINES_DAY = _custom_effect(2, "VALENTINE'S DAY", [0xFF0000, 0xFFFFFF], 255)


class _Controller:
    """A Trimlight controller that does what the measured one did, and no more."""

    def __init__(self, effects=(NEW_YEAR, VALENTINES_DAY), *, showing=1) -> None:
        self.effects: dict[int, dict[str, Any]] = {e["id"]: dict(e) for e in effects}
        self.lit = False
        # The effect on the strip, or the last one that was, and its pattern
        # as the strip has it (a save does not repaint it; showing it does).
        self.showing: int | None = showing if effects else None
        self.pattern: dict[str, Any] | None = (
            self._pattern_of(self.effects[showing]) if effects else None
        )
        # When a request to report last reached it while off, if nothing has
        # been acted on since.
        self._asked: float | None = None
        # Whether it has done nothing with one command since that request.
        self._swallowed = False
        self._deaf_until: float | None = None
        # When the strip was brought on, while that is recent enough to matter.
        self._brought_on: float | None = None
        # Whether it took a pattern while it was off. It then does nothing
        # with what it is sent, until it is next asked to report.
        self._took_pattern_while_off = False
        # What the cloud lists as saved, which runs behind the controller.
        self._listed = {effect_id: dict(e) for effect_id, e in self.effects.items()}
        self._to_list: list[tuple[float, int]] = []
        self._to_unlist: list[tuple[float, int]] = []
        # When the last command of any kind was answered, and the last delete
        # it carried out.
        self._commanded: float | None = None
        self._deleted: float | None = None
        self._reports: list[tuple[float, dict[str, Any]]] = [
            (float("-inf"), self._detail(on=False, asked=float("-inf")))
        ]
        self.watch()

    def watch(self) -> None:
        """Start a fresh record of what is done to the controller."""
        # Commands it acted on, and commands it did nothing with.
        self.acted: list[str] = []
        self.ignored: list[str] = []
        # How long after a request to report each command came that was the
        # first to reach it since.
        self.clearances: list[float] = []
        # Things done to it that the run never tried.
        self.untried: list[str] = []

    @staticmethod
    def _pattern_of(effect: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in effect.items() if k not in ("id", "name")}

    # -- commands --------------------------------------------------------- #

    def _acts_on(self, label: str, sent: float, answered: float) -> bool:
        """Decide what becomes of a command, the way the runs saw it decided."""
        before, self._commanded = self._commanded, answered
        if self._deleted is not None and sent - self._deleted < DELETE_CLEAR:
            self.untried.append(
                f"{label} sent {sent - self._deleted:.2f} s after a delete"
            )
            return False
        if label.startswith("delete"):
            if not self.lit:
                self.untried.append("a delete sent to a controller that is off")
                return False
            if before is not None and sent - before < DELETE_CLEAR:
                self.untried.append(
                    f"a delete sent {sent - before:.2f} s after the command"
                    " before it"
                )
                return False
        if self._took_pattern_while_off:
            # The power-on and the pattern, sent again 7 s later, did nothing:
            # 3 times of 3. Nothing else was sent to a controller left so.
            if label not in ("on", "pattern"):
                self.untried.append(
                    f"{label} sent to a controller that took a pattern while"
                    " it was off"
                )
            return False
        if self._deaf_until is not None and sent < self._deaf_until:
            return False
        if self.lit or self._asked is None:
            # On, or off and not asked to report since it went off: it acted
            # on everything, at once.
            return True
        since = sent - self._asked
        if not self._swallowed:
            self.clearances.append(since)
        if since < LOST_FOR:
            return False
        if not self._swallowed:
            self._swallowed = True
            return False
        # The one command it acts on. It is then deaf for a while, and no
        # longer has a command to swallow.
        self._asked = None
        self._swallowed = False
        self._deaf_until = answered + DEAF_FOR
        return True

    def switch(self, state: int, sent: float, answered: float) -> None:
        label = "on" if state else "off"
        if not self._acts_on(label, sent, answered):
            self.ignored.append(label)
            return
        self.acted.append(label)
        if not state:
            self.lit = False
            self._asked = None
            self._swallowed = False
            self._deaf_until = None
            self._brought_on = None
        elif not self.lit:
            # It comes back on with what it last showed.
            self.lit = True
            self._brought_on = answered

    def view(self, effect_id: int, sent: float, answered: float) -> None:
        label = f"view {effect_id}"
        if effect_id not in self.effects or not self._acts_on(
            label, sent, answered
        ):
            self.ignored.append(label)
            return
        self.acted.append(label)
        self.showing = effect_id
        self.pattern = self._pattern_of(self.effects[effect_id])
        if not self.lit:
            self.lit = True
            self._brought_on = answered

    def save(self, effect: dict[str, Any], sent: float, answered: float) -> int:
        """Save an effect; return the id the cloud answers with either way."""
        effect_id = effect["id"]
        if effect_id == -1:
            effect_id = max([*self.effects, *self._listed, 0]) + 1
        label = f"save {effect_id} at {effect['brightness']}"
        if not self._acts_on(label, sent, answered):
            self.ignored.append(label)
            return effect_id
        self.acted.append(label)
        self.effects[effect_id] = {**effect, "id": effect_id}
        self._to_list.append((answered, effect_id))
        return effect_id

    def delete(self, effect_id: int, sent: float, answered: float) -> None:
        """Delete a saved effect, where a delete was seen to be carried out."""
        label = f"delete {effect_id}"
        if effect_id not in self.effects or not self._acts_on(label, sent, answered):
            self.ignored.append(label)
            return
        if effect_id == self.showing:
            self.untried.append("a delete of the effect the strip is showing")
        self.acted.append(label)
        del self.effects[effect_id]
        self._to_unlist.append((answered, effect_id))
        self._deleted = answered

    @staticmethod
    def as_run(pattern: dict[str, Any]) -> dict[str, Any]:
        """A pattern as the controller reports it once it has taken it.

        As it was sent, with the pixel list filled up to its 30 entries.
        """
        if "pixels" not in pattern:
            return dict(pattern)
        pixels = [dict(entry) for entry in pattern["pixels"]]
        pixels += [
            {"index": i, "count": 0, "color": 0, "disable": False}
            for i in range(len(pixels), 30)
        ]
        return {**pattern, "pixels": pixels}

    def preview(self, pattern: dict[str, Any], sent: float, answered: float) -> None:
        """Take a pattern sent through the preview endpoint, which saves nothing."""
        label = "pattern"
        asked = self._asked is not None
        if not self._acts_on(label, sent, answered):
            self.ignored.append(label)
            return
        if self.lit:
            if (
                self._brought_on is not None
                and sent - self._brought_on < PATTERN_SHOWN_AFTER
            ):
                self.untried.append(
                    f"a pattern sent {sent - self._brought_on:.2f} s after the"
                    " strip was brought on"
                )
                self.ignored.append(label)
                return
            # On: it showed every pattern it was sent, at once.
            self.acted.append(label)
            self.showing = None
            self.pattern = self.as_run(pattern)
            return
        if not asked:
            self.untried.append(
                "a pattern sent to a controller that is off and has not been"
                " asked to report since it went off"
            )
        # Off: the pattern is from then on what it reports as its current
        # effect, and the strip stays dark. 3 times of 3.
        self.acted.append(label)
        self.showing = None
        self.pattern = self.as_run(pattern)
        self._took_pattern_while_off = True

    def use_the_app(self, at: float, *, effect: int | None = None) -> None:
        """Switch the strip from the Trimlight app: on with ``effect``, else off.

        The app is taken to get its way, however it goes about it.
        """
        self._asked = None
        self._swallowed = False
        self._deaf_until = None
        self._took_pattern_while_off = False
        if effect is None:
            self.lit = False
            self._brought_on = None
            return
        self.lit = True
        self._brought_on = at
        self.showing = effect
        self.pattern = self._pattern_of(self.effects[effect])

    # -- reports ---------------------------------------------------------- #

    def asked_to_report(self, sent: float, answered: float) -> None:
        if self._deleted is not None and sent - self._deleted < DELETE_CLEAR:
            self.untried.append(
                f"asked to report {sent - self._deleted:.2f} s after a delete"
            )
        if (
            self.lit
            and self._brought_on is not None
            and sent - self._brought_on < UNDISTURBED_FOR
        ):
            self.untried.append(
                f"asked to report {sent - self._brought_on:.2f} s after the"
                " strip was brought on"
            )
            self.lit = False
        if not self.lit:
            # Whatever it had swallowed, it starts over: a request to report
            # between the power-on and the effect command left the strip dark.
            # So does one that took a pattern while off: asked to report, it
            # was lit by "power on, show the effect" again, 6 times of 6.
            self._asked = answered
            self._swallowed = False
            self._took_pattern_while_off = False
        on = self.lit and (
            self._brought_on is None or sent - self._brought_on >= REPORTS_ON_AFTER
        )
        self._reports.append((answered + REPORT_TAKES, self._detail(on, sent)))

    def report(self, sent: float) -> dict[str, Any]:
        """Return the detail the cloud holds: the newest report it has by now."""
        ready = [detail for ready_at, detail in self._reports if ready_at <= sent]
        return ready[-1]

    def _detail(self, on: bool, asked: float) -> dict[str, Any]:
        still_to_list = []
        for saved_at, effect_id in getattr(self, "_to_list", []):
            if effect_id not in self.effects:
                continue  # Deleted again since.
            if asked - saved_at >= LISTED_AFTER:
                self._listed[effect_id] = dict(self.effects[effect_id])
            else:
                still_to_list.append((saved_at, effect_id))
        self._to_list = still_to_list
        # How long a delete takes to show in the list was not timed. It is
        # taken to be as slow as a save was seen to be.
        still_to_unlist = []
        for deleted_at, effect_id in getattr(self, "_to_unlist", []):
            if effect_id in self.effects:
                continue  # Its id has gone to an effect saved since.
            if asked - deleted_at >= LISTED_AFTER:
                self._listed.pop(effect_id, None)
            else:
                still_to_unlist.append((deleted_at, effect_id))
        self._to_unlist = still_to_unlist
        return {
            "name": "Front House",
            "switchState": 1 if on else 0,
            "connectivity": 1,
            "state": 0,
            "colorOrder": 0,
            "ic": 0,
            "fwVersionName": "1.17.75",
            "ports": [{"id": 1, "start": 1, "end": 76}],
            "effects": [dict(e) for e in self._listed.values()],
            # The running pattern, with no id: that is how a controller
            # reports it.
            "currentEffect": dict(self.pattern) if self.pattern else None,
            "combinedEffect": {"effectIds": [], "interval": 5},
            "daily": [],
            "calendar": [],
        }

    def story(self) -> str:
        """Say what was done to the controller, for a failing assertion."""
        return (
            f"lit={self.lit} showing={self.showing}"
            f" brightness={(self.pattern or {}).get('brightness')}"
            f" acted={self.acted} ignored={self.ignored}"
            f" clearances={[round(c, 2) for c in self.clearances]}"
            f" untried={self.untried}"
        )


# --------------------------------------------------------------------------- #
# The controller against the run's own records                                #
# --------------------------------------------------------------------------- #


def _send(controller: _Controller, sent: float, what: str, *args: Any) -> float:
    """Send one request the way the lab script did; return when it was answered."""
    answered = sent + ANSWER_TAKES
    if what == "report":
        controller.asked_to_report(sent, answered)
    elif what == "on":
        controller.switch(1, sent, answered)
    elif what == "off":
        controller.switch(0, sent, answered)
    elif what == "view":
        controller.view(args[0], sent, answered)
    elif what == "pattern":
        controller.preview(args[0], sent, answered)
    else:
        effect_id, brightness = args
        controller.save(
            {**controller.effects[effect_id], "brightness": brightness},
            sent,
            answered,
        )
    return answered


def _reports_on(controller: _Controller, asked: float) -> bool:
    """Ask for a report at ``asked`` and read it a second after the answer."""
    answered = _send(controller, asked, "report")
    return controller.report(answered + REPORT_TAKES)["switchState"] == 1


def _off_and_polled() -> _Controller:
    """A controller switched off at 0 and asked to report at 16, as in the run."""
    controller = _Controller()
    _send(controller, 16.00, "report")
    return controller


# Each sequence as the run sent it, with the times it was sent at (seconds
# after the switch-off), and what the strip then did: (lit, effect, brightness).
_MEASURED = {
    # Trials 32, 37 and 36 more: 38 of 38 lit.
    "power on, show the effect": (
        [(25.00, "on"), (25.63, "view", 1)],
        (True, 1, 171),
    ),
    "power on, show another effect": (
        [(25.00, "on"), (25.63, "view", 2)],
        (True, 2, 255),
    ),
    # 0 of 18 lit.
    "power on alone": ([(25.00, "on")], (False, 1, 171)),
    # 0 of 2.
    "show the effect alone": ([(25.00, "view", 1)], (False, 1, 171)),
    # How a turn-on with a brightness used to be sent: 0 of 13 lit, and the
    # save arrived.
    "power on, save, show": (
        [(25.00, "on"), (25.62, "save", 1, 230), (26.24, "view", 1)],
        (False, 1, 171),
    ),
    # Trials 35, 53 and three more: 5 of 5 lit, at the new brightness.
    "power on, show, wait 5 s, power on, save, show": (
        [
            (45.11, "on"), (45.74, "view", 2),
            (51.05, "on"), (51.67, "save", 1, 230), (52.29, "view", 1),
        ],
        (True, 1, 230),
    ),
    # Trials 87 and 92: lit, at the new brightness.
    "power on, save and show, 5 s apart": (
        [(25.00, "on"), (30.32, "save", 1, 205), (35.64, "view", 1)],
        (True, 1, 205),
    ),
    # 9 of 9: the second effect was dropped.
    "power on, show one effect, then another at once": (
        [(25.00, "on"), (25.63, "view", 2), (26.25, "view", 1)],
        (True, 2, 255),
    ),
    # Trials 80 and 93: still dropped 3 s later.
    "power on, show one effect, then another 3 s later": (
        [(25.00, "on"), (28.32, "view", 2), (31.64, "view", 1)],
        (True, 2, 255),
    ),
    # 4 of 4: acted on 5 s later.
    "power on, show one effect, then power on and another 5 s later": (
        [(25.00, "on"), (25.63, "view", 2), (30.95, "on"), (31.57, "view", 1)],
        (True, 1, 171),
    ),
    # Trials 88 and 94: the save was lost and the power-on lit the strip.
    "save, power on": (
        [(25.00, "save", 1, 230), (25.62, "on")],
        (True, 1, 171),
    ),
    # Trial 83.
    "show the effect, power on": (
        [(25.00, "view", 2), (25.62, "on")],
        (True, 1, 171),
    ),
    # Trial 84: a request to report between the two left the strip dark.
    "power on, a request to report, show the effect": (
        [(25.00, "on"), (25.62, "report"), (26.92, "view", 1)],
        (False, 1, 171),
    ),
    # The way the run brought the strip on between trials, 41 of 41: the
    # power-on 1.7 s after a request to report was lost, the first effect was
    # the command the controller did nothing with, and the second lit it.
    "power on 1.7 s after a request to report, then two effects": (
        [(18.01, "on"), (21.31, "view", 2), (24.62, "view", 1)],
        (True, 1, 171),
    ),
}


@pytest.mark.parametrize("sequence", _MEASURED)
def test_controller_does_what_the_run_recorded(sequence):
    """The stand-in controller gives the result the real one gave."""
    steps, (lit, effect, brightness) = _MEASURED[sequence]
    controller = _off_and_polled()
    for sent, what, *args in steps:
        _send(controller, sent, what, *args)

    assert controller.lit is lit, controller.story()
    assert controller.showing == effect, controller.story()
    assert controller.pattern["brightness"] == brightness, controller.story()
    assert controller.untried == []


def test_controller_not_asked_to_report_since_it_went_off_takes_everything():
    """Trials 78, 91 and 160: no poll since the switch-off, and all of it worked.

    The old sequence with a brightness lit the strip at that brightness, and
    another effect was shown, straight away.
    """
    controller = _Controller()
    _send(controller, 25.00, "on")
    _send(controller, 25.62, "save", 1, 230)
    _send(controller, 26.24, "view", 1)
    assert (controller.lit, controller.showing) == (True, 1)
    assert controller.pattern["brightness"] == 230
    assert controller.ignored == []

    controller = _Controller()
    _send(controller, 900.00, "on")
    _send(controller, 900.75, "view", 2)
    assert (controller.lit, controller.showing) == (True, 2)


def test_controller_that_is_on_takes_everything():
    """Every command sent to a lit strip was acted on, polled or not."""
    controller = _off_and_polled()
    _send(controller, 25.00, "on")
    _send(controller, 25.63, "view", 1)
    assert _reports_on(controller, 34.00)

    _send(controller, 36.00, "save", 1, 230)
    _send(controller, 36.62, "view", 1)
    assert controller.pattern["brightness"] == 230
    _send(controller, 37.24, "view", 2)
    assert controller.showing == 2
    _send(controller, 37.86, "off")
    assert not controller.lit
    assert controller.ignored == ["on"]


def test_controller_reports_on_only_once_it_has_come_on():
    """Trial 32: "off" when asked 3 s after the turn-on, "on" when asked 8 s after."""
    controller = _off_and_polled()
    _send(controller, 25.00, "on")
    answered = _send(controller, 25.63, "view", 1)

    assert not _reports_on(controller, answered + 3.0)
    assert _reports_on(controller, answered + 8.0)
    assert controller.untried == []


def test_cloud_hands_out_the_report_before_when_read_too_soon():
    """The soak trial: read 0.4 s after the request, the detail was a poll old."""
    controller = _off_and_polled()
    _send(controller, 25.00, "on")
    _send(controller, 25.63, "view", 1)

    answered = _send(controller, 56.00, "report")
    assert controller.report(answered + 0.4)["switchState"] == 0
    assert controller.report(answered + 1.0)["switchState"] == 1


# --------------------------------------------------------------------------- #
# The controller against the probe's records: patterns                         #
# --------------------------------------------------------------------------- #

# Patterns as the show_pattern action sends them: for one of your own, only
# the colours in use.
BLUE_AND_YELLOW = {
    "category": 1,
    "mode": 0,
    "speed": 100,
    "brightness": 255,
    "pixels": [
        {"index": 0, "count": 4, "color": 0x0000FF, "disable": False},
        {"index": 1, "count": 4, "color": 0xFFC800, "disable": False},
    ],
}
ORANGE_AND_WHITE = {
    **BLUE_AND_YELLOW,
    "pixels": [
        {"index": 0, "count": 4, "color": 0xFF5000, "disable": False},
        {"index": 1, "count": 4, "color": 0xFFFFFF, "disable": False},
    ],
}
CYAN_WAVE = {
    "category": 0,
    "mode": 42,
    "speed": 100,
    "brightness": 255,
    "pixelLen": 10,
    "reverse": False,
}

# Each sequence as the probe sent it, with the times it was sent at: the
# first command 9.0 s after the request to report was answered. And whether
# the strip then lit. Lit or not, the pattern was from then on what the
# controller reported as its current effect.
_MEASURED_WITH_A_PATTERN = {
    # 0 of 3 lit.
    "power on, the pattern": (
        [(25.31, "on"), (25.95, "pattern", BLUE_AND_YELLOW)],
        False,
    ),
    # 3 of 3 lit, showing the pattern.
    "power on, show the effect, wait 7 s, power on, the pattern": (
        [
            (25.31, "on"), (25.95, "view", 1),
            (33.28, "on"), (33.91, "pattern", BLUE_AND_YELLOW),
        ],
        True,
    ),
    # 0 of 3 lit.
    "power on, the pattern, wait 7 s, and both again": (
        [
            (25.31, "on"), (25.95, "pattern", BLUE_AND_YELLOW),
            (33.28, "on"), (33.92, "pattern", BLUE_AND_YELLOW),
        ],
        False,
    ),
    # 2 of 2 lit, showing the pattern.
    "power on twice, wait 7 s, power on, the pattern": (
        [
            (25.31, "on"), (25.94, "on"),
            (33.28, "on"), (33.92, "pattern", BLUE_AND_YELLOW),
        ],
        True,
    ),
}


@pytest.mark.parametrize("sequence", _MEASURED_WITH_A_PATTERN)
def test_controller_does_with_a_pattern_what_the_probe_recorded(sequence):
    """The stand-in controller gives the result the real one gave."""
    steps, lit = _MEASURED_WITH_A_PATTERN[sequence]
    controller = _off_and_polled()
    for sent, what, *args in steps:
        answered = _send(controller, sent, what, *args)

    assert controller.lit is lit, controller.story()
    assert controller.untried == []
    # Asked 10 s later, it reported whether it was on, and the pattern as its
    # current effect: as sent, the pixel list filled up, and no id.
    answered = _send(controller, answered + 10.0, "report")
    report = controller.report(answered + REPORT_TAKES)
    assert report["switchState"] == (1 if lit else 0)
    assert report["currentEffect"] == {
        **BLUE_AND_YELLOW,
        "pixels": [
            *BLUE_AND_YELLOW["pixels"],
            *[
                {"index": i, "count": 0, "color": 0, "disable": False}
                for i in range(2, 30)
            ],
        ],
    }


def test_request_to_report_starts_a_controller_that_took_a_pattern_over():
    """After each dark trial the strip was lit again the usual way, 6 times of 6.

    The controller was asked to report, and sent "power on, show the effect"
    9.0 s after that was answered.
    """
    controller = _off_and_polled()
    _send(controller, 25.31, "on")
    answered = _send(controller, 25.95, "pattern", BLUE_AND_YELLOW)
    assert not controller.lit

    answered = _send(controller, answered + 35.0, "report")
    _send(controller, answered + 9.0, "on")
    _send(controller, answered + 9.63, "view", 1)

    assert (controller.lit, controller.showing) == (True, 1), controller.story()
    assert controller.untried == []


def test_controller_that_took_a_pattern_while_off_was_sent_nothing_else():
    """Only the power-on and the pattern were sent to a controller left so.

    So whatever else it is sent counts as doing nothing, and is noted.
    """
    controller = _off_and_polled()
    _send(controller, 25.31, "on")
    answered = _send(controller, 25.95, "pattern", BLUE_AND_YELLOW)

    _send(controller, answered + 7.0, "on")
    _send(controller, answered + 7.63, "view", 1)

    assert not controller.lit
    assert controller.untried == [
        "view 1 sent to a controller that took a pattern while it was off"
    ]


def test_controller_that_is_on_shows_every_pattern_at_once():
    """Twelve patterns of twelve, of both kinds, on a strip that was lit.

    Of two sent 0.3 s apart, the second was the one that stayed. Switched
    off and on again six seconds later, with no request to report in
    between, the strip came back showing the pattern.
    """
    controller = _off_and_polled()
    _send(controller, 25.00, "on")
    _send(controller, 25.63, "view", 1)
    assert _reports_on(controller, 34.00)

    _send(controller, 36.00, "pattern", CYAN_WAVE)
    assert (controller.lit, controller.showing) == (True, None)
    # A built-in animation is reported as it was sent: it has no pixel list.
    assert controller.pattern == CYAN_WAVE

    answered = _send(controller, 40.00, "pattern", BLUE_AND_YELLOW)
    _send(controller, answered + 0.3, "pattern", ORANGE_AND_WHITE)
    assert controller.pattern == _Controller.as_run(ORANGE_AND_WHITE)
    assert len(controller.pattern["pixels"]) == 30

    answered = _send(controller, 50.00, "off")
    assert not controller.lit
    _send(controller, answered + 6.0, "on")
    assert controller.lit
    assert controller.pattern == _Controller.as_run(ORANGE_AND_WHITE)
    # Nothing went astray but the power-on at 25.00, as ever.
    assert controller.ignored == ["on"]
    assert controller.untried == []


def test_pattern_sent_sooner_than_any_that_was_tried_counts_as_not_shown():
    """What the probe did not try gets the outcome worse for Home Assistant."""
    controller = _off_and_polled()
    _send(controller, 25.31, "on")
    answered = _send(controller, 25.95, "view", 1)

    _send(controller, answered + 6.0, "pattern", BLUE_AND_YELLOW)

    assert (controller.lit, controller.showing) == (True, 1)
    assert controller.untried == [
        "a pattern sent 6.00 s after the strip was brought on"
    ]


def test_pattern_sent_to_a_controller_that_was_never_asked_to_report_is_noted():
    """Off, not asked to report since, and sent a pattern: never tried either."""
    controller = _Controller()

    _send(controller, 25.00, "pattern", BLUE_AND_YELLOW)

    assert not controller.lit
    assert controller.untried == [
        "a pattern sent to a controller that is off and has not been asked to"
        " report since it went off"
    ]


# --------------------------------------------------------------------------- #
# Home Assistant, the integration and the controller on one clock              #
# --------------------------------------------------------------------------- #


async def _let_everything_run() -> None:
    """Yield until nothing in the event loop is ready to run."""
    loop = asyncio.get_running_loop()
    quiet = 0
    for _ in range(2000):
        await asyncio.sleep(0)
        ready = getattr(loop, "_ready", None)
        if ready is not None and not ready:
            quiet += 1
            if quiet == 2:
                return
        else:
            quiet = 0


class _Clock:
    """A clock that moves only when everything is waiting on it.

    Stands in for the ``time`` module wherever the integration reads the
    clock, and for its waits. A wait hands back control at once in real time
    and the clock jumps to the moment the next one is due, so a turn-on that
    takes a quarter of a minute costs a test nothing.
    """

    def __init__(self) -> None:
        self.now = 50_000.0
        self._sleepers: list[tuple[float, int, asyncio.Future[None]]] = []
        self._order = itertools.count()

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return real_time.time()  # Only for the signature on a request.

    async def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        woken: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        heapq.heappush(self._sleepers, (self.now + seconds, next(self._order), woken))
        await woken

    def _wake_next(self, no_later_than: float | None) -> bool:
        while self._sleepers and self._sleepers[0][2].done():
            heapq.heappop(self._sleepers)  # Cancelled while it slept.
        if not self._sleepers:
            return False
        due = self._sleepers[0][0]
        if no_later_than is not None and due > no_later_than:
            return False
        _, _, woken = heapq.heappop(self._sleepers)
        self.now = max(self.now, due)
        woken.set_result(None)
        return True

    async def run(self, seconds: float) -> None:
        """Let ``seconds`` go by."""
        until = self.now + seconds
        while True:
            await _let_everything_run()
            if not self._wake_next(until):
                break
        self.now = until

    async def until(self, awaitable) -> Any:
        """Let time go by until ``awaitable`` is done; return its result."""
        task = asyncio.ensure_future(awaitable)
        stuck_since = real_time.monotonic()
        while True:
            await _let_everything_run()
            if task.done():
                return task.result()
            if self._wake_next(None):
                stuck_since = real_time.monotonic()
            elif real_time.monotonic() - stuck_since > 10:
                task.cancel()
                raise AssertionError("nothing is left that could finish it")
            else:
                await asyncio.sleep(0.001)  # Something outside the loop.


class _AsyncioOnTheClock:
    """The ``asyncio`` module for the API client, with its waits on the clock."""

    def __init__(self, clock: _Clock) -> None:
        self.sleep = clock.sleep

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)


class _Answer:
    """What the API client reads off an aiohttp response."""

    def __init__(self, payload: Any) -> None:
        self._body = {"code": 0, "desc": "success", "payload": payload}

    def raise_for_status(self) -> None:
        return None

    async def json(self) -> dict[str, Any]:
        return self._body


class _Cloud:
    """Trimlight's cloud as the API client sees it: an aiohttp session.

    It answers every command with success, whatever the controller then does
    with it. That is the whole difficulty.
    """

    def __init__(self, clock: _Clock, controller: _Controller, takes: float) -> None:
        self._clock = clock
        self._controller = controller
        self.takes = takes
        self._busy = False
        # While set, a request to report does not reach the controller.
        self.reports_lost = False

    async def request(self, method: str, url: str, headers=None, json=None) -> _Answer:
        # The real cloud answers error 20000 to requests that overlap.
        assert not self._busy, "two requests at once"
        self._busy = True
        try:
            sent = self._clock.now
            await self._clock.sleep(self.takes)
            answered = self._clock.now
        finally:
            self._busy = False
        return _Answer(self._handle(url.split("/resources/")[1], json or {}, sent, answered))

    def _handle(self, path: str, body: dict[str, Any], sent: float, answered: float) -> Any:
        controller = self._controller
        if path == "devices":
            entry = {
                "deviceId": DEVICE_ID,
                "name": "Front House",
                "connectivity": 1,
                "state": 0,
                "fwVersionName": "1.17.75",
            }
            return {"total": 1, "current": 0, "data": [entry]}
        assert body["deviceId"] == DEVICE_ID
        if path == "device/notify-update-shadow":
            if not self.reports_lost:
                controller.asked_to_report(sent, answered)
            return None
        if path == "device/get":
            return controller.report(sent)
        payload = body["payload"]
        if path == "device/update":
            controller.switch(payload["switchState"], sent, answered)
            return None
        if path == "device/effect/view":
            controller.view(payload["id"], sent, answered)
            return None
        if path == "device/effect/save":
            return {"id": controller.save(payload, sent, answered)}
        if path == "device/effect/preview":
            controller.preview(payload, sent, answered)
            return None
        if path == "device/effect/delete":
            controller.delete(payload["id"], sent, answered)
            return None
        raise AssertionError(f"a request the API client is not known to make: {path}")


class _House:
    """Home Assistant with the integration set up against a controller."""

    def __init__(self, hass, clock: _Clock, cloud: _Cloud, controller: _Controller, coordinator) -> None:
        self.hass = hass
        self.clock = clock
        self.cloud = cloud
        self.controller = controller
        self.coordinator = coordinator
        self.next_poll = 0.0
        self._polling: asyncio.Future[None] | None = None

    def start_polling(self) -> None:
        # The test's clock does the polling, not Home Assistant's own timer.
        self.coordinator.update_interval = None
        self._polling = asyncio.ensure_future(self._poll_for_ever())

    async def _poll_for_ever(self) -> None:
        while True:
            self.next_poll = self.clock.now + UPDATE_INTERVAL
            await self.clock.sleep(UPDATE_INTERVAL)
            await self.coordinator.async_refresh()

    async def stop_polling(self) -> None:
        if self._polling is not None:
            self._polling.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._polling

    def call(self, service: str, **data: Any) -> asyncio.Future[Any]:
        """Start a light service call, as an automation or the UI would."""
        return asyncio.ensure_future(
            self.hass.services.async_call(
                "light", service, {"entity_id": ENTITY_ID, **data}, blocking=True
            )
        )

    def show_pattern(self, **fields: Any) -> asyncio.Future[Any]:
        """Start a call of the show_pattern action."""
        return self.action(SERVICE_SHOW_PATTERN, **fields)

    def action(self, service: str, **fields: Any) -> asyncio.Future[Any]:
        """Start a call of one of the integration's own actions."""
        return asyncio.ensure_future(
            self.hass.services.async_call(
                DOMAIN, service, {"entity_id": ENTITY_ID, **fields}, blocking=True
            )
        )

    async def patterns(self) -> dict[str, Any]:
        """Return what the get_patterns action answers for the light."""
        response = await self.hass.services.async_call(
            DOMAIN, SERVICE_GET_PATTERNS, {"entity_id": ENTITY_ID},
            blocking=True, return_response=True,
        )
        return response[ENTITY_ID]

    @property
    def effect_list(self) -> list[str]:
        return self.state.attributes["effect_list"]

    async def to_the_poll_and(self, seconds: float) -> None:
        """Let time go by until ``seconds`` after the next poll has begun."""
        await self.clock.run(self.next_poll - self.clock.now + seconds)

    async def switch_off_and_leave_it(self) -> None:
        """Turn the light off and leave it off long enough to be polled."""
        done = self.call("turn_off")
        await self.clock.run(UPDATE_INTERVAL + 10)
        done.result()
        assert not self.controller.lit
        assert self.state.state == STATE_OFF

    @property
    def state(self):
        return self.hass.states.get(ENTITY_ID)

    @property
    def shows(self) -> tuple[str, str | None, int | None]:
        """What Home Assistant shows for the light: state, effect, brightness."""
        state = self.state
        return (
            state.state,
            state.attributes.get(ATTR_EFFECT),
            state.attributes.get(ATTR_BRIGHTNESS),
        )


@contextlib.asynccontextmanager
async def _house(hass, controller: _Controller, *, answer_takes: float = ANSWER_TAKES):
    """Set the integration up against ``controller`` and start polling it."""
    clock = _Clock()
    cloud = _Cloud(clock, controller, answer_takes)
    # These tests live through days of polling. Tracing where every future
    # was made, and formatting every debug line, is most of what that costs.
    loop = asyncio.get_running_loop()
    loop_debug = loop.get_debug()
    loop.set_debug(False)
    loggers = [logging.getLogger(name) for name in ("custom_components", "homeassistant")]
    levels = [logger.level for logger in loggers]
    for logger in loggers:
        logger.setLevel(logging.WARNING)
    with (
        patch("custom_components.trimlight_edge.async_get_clientsession", return_value=cloud),
        patch("custom_components.trimlight_edge.api.time", clock),
        patch("custom_components.trimlight_edge.api.asyncio", _AsyncioOnTheClock(clock)),
        patch("custom_components.trimlight_edge.coordinator.time", clock),
        patch("custom_components.trimlight_edge.light.time", clock),
        patch("custom_components.trimlight_edge.coordinator._pause", clock.sleep),
        patch("custom_components.trimlight_edge.light._pause", clock.sleep),
    ):
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="Trimlight (measured)",
            data={CONF_CLIENT_ID: "client", CONF_CLIENT_SECRET: "secret"},
            unique_id="client",
        )
        entry.add_to_hass(hass)
        assert await clock.until(hass.config_entries.async_setup(entry.entry_id))
        house = _House(hass, clock, cloud, controller, entry.runtime_data)
        house.start_polling()
        try:
            yield house
        finally:
            await house.stop_polling()
            await clock.until(hass.config_entries.async_unload(entry.entry_id))
            loop.set_debug(loop_debug)
            for logger, level in zip(loggers, levels, strict=True):
                logger.setLevel(level)


def _retries(caplog) -> int:
    """Count the times Home Assistant sent a turn-on a second time."""
    return sum("Sending the turn-on again" in r.getMessage() for r in caplog.records)


# A turn-on at every quarter second of the poll cycle: 30 s between polls, and
# the three seconds a poll itself takes. And one at, just before and just
# after each moment a poll does something: lists the devices (0), is answered
# (0.31), asks the controller to report (0.61), is answered (0.92), reads the
# detail (2.42), is answered (2.73), and starts again (32.73).
_EVERY_POINT_OF_THE_CYCLE = sorted(
    {
        *(quarter / 4 for quarter in range(4 * 34)),
        *(
            round(moment + nudge, 2)
            for moment in (0.31, 0.61, 0.92, 2.42, 2.73, 32.73)
            for nudge in (-0.01, 0.0, 0.01)
        ),
    }
)

RED = (0.0, 100.0)
GREEN = (120.0, 100.0)


async def _turn_on_at_every_point(house: _House, caplog, turn_on, expect) -> None:
    """Turn the light on from off at each point of the poll cycle.

    ``turn_on(n)`` gives the service data for the n-th go, and ``expect(n)``
    what the strip must then show: (effect id, brightness, colour), with None
    for what does not matter.
    """
    controller = house.controller
    for n, point in enumerate(_EVERY_POINT_OF_THE_CYCLE):
        await house.switch_off_and_leave_it()
        await house.to_the_poll_and(point)
        controller.watch()
        asked = house.clock.now

        done = house.call("turn_on", **turn_on(n))
        await house.clock.until(done)
        took = house.clock.now - asked
        # Long enough for a second try to have been made, were one needed.
        await house.clock.run(2 * UPDATE_INTERVAL + 10)

        where = f"{point} s into the poll cycle: {controller.story()}"
        effect, brightness, colour = expect(n)
        assert controller.lit, where
        assert controller.showing == effect, where
        if brightness is not None:
            assert controller.pattern["brightness"] == brightness, where
        if colour is not None:
            assert controller.pattern["pixels"][0]["color"] == colour, where
        # Not one command more than the controller was measured to need went
        # astray: the power-on it swallows, and nothing else.
        assert controller.ignored == ["on"], where
        # Never closer behind a poll than the turn-ons that worked.
        assert min(controller.clearances) >= PROVEN_CLEAR, where
        assert controller.untried == [], where
        assert _retries(caplog) == 0, where
        assert house.state.state == STATE_ON, where
        # Up to 9 s to get clear of a poll, 7 s for the strip to come on.
        assert took < 20, where


async def test_nightly_automation_lights_the_strip_whenever_it_runs(hass, caplog):
    """The automation behind the report: an effect and a brightness, from off.

    ``light.turn_on`` with ``effect: NEW YEAR`` and ``brightness: 230`` left
    the real strip dark every time it was sent the old way. Here it has to
    light it, showing that effect at that brightness, wherever in the poll
    cycle the automation happens to fire, and without needing a second try.
    """
    controller = _Controller()
    async with _house(hass, controller) as house:
        await _turn_on_at_every_point(
            house, caplog,
            # A different brightness each night, so each one has to arrive.
            lambda n: {ATTR_EFFECT: "NEW YEAR", ATTR_BRIGHTNESS: 230 - n % 2 * 60},
            lambda n: (1, 230 - n % 2 * 60, None),
        )
        assert house.shows == (STATE_ON, "NEW YEAR", 170)


async def test_plain_turn_on_lights_the_strip_whenever_it_is_asked_for(hass, caplog):
    """The toggle on the device page: on, showing what the strip last showed."""
    controller = _Controller()
    async with _house(hass, controller) as house:
        await _turn_on_at_every_point(
            house, caplog, lambda n: {}, lambda n: (1, 171, None)
        )
        assert house.shows == (STATE_ON, "NEW YEAR", 171)


async def test_effect_turn_on_lights_the_strip_whenever_it_is_asked_for(hass, caplog):
    """An effect picked for a light that is off, a different one each time."""
    controller = _Controller()
    names = {1: "NEW YEAR", 2: "VALENTINE'S DAY"}
    async with _house(hass, controller) as house:
        await _turn_on_at_every_point(
            house, caplog,
            lambda n: {ATTR_EFFECT: names[1 + n % 2]},
            lambda n: (1 + n % 2, None, None),
        )


async def test_brightness_turn_on_lights_the_strip_whenever_it_is_asked_for(
    hass, caplog
):
    """A brightness alone: the effect the strip last showed, at that brightness."""
    controller = _Controller()
    async with _house(hass, controller) as house:
        await _turn_on_at_every_point(
            house, caplog,
            lambda n: {ATTR_BRIGHTNESS: 200 - n % 2 * 100},
            lambda n: (1, 200 - n % 2 * 100, None),
        )


async def test_colour_turn_on_lights_the_strip_whenever_it_is_asked_for(hass, caplog):
    """A colour picked for a light that is off, in turn with a named effect.

    So the colour is picked both after an effect was last showing and after
    the colour itself was, which is the case the report singled out.
    """
    controller = _Controller()
    slot = 3  # The id the colour slot gets when it is first saved.

    def turn_on(n):
        if n % 3 == 2:
            return {ATTR_EFFECT: "NEW YEAR"}
        return {ATTR_HS_COLOR: RED if n % 3 else GREEN}

    def expect(n):
        if n % 3 == 2:
            return (1, None, None)
        return (slot, None, 0xFF0000 if n % 3 else 0x00FF00)

    async with _house(hass, controller) as house:
        await _turn_on_at_every_point(house, caplog, turn_on, expect)
        assert controller.effects[slot]["name"] == HA_COLOR_EFFECT_NAME
        # One slot, used again each time, and no stray copies of it.
        assert sorted(controller.effects) == [1, 2, slot]


async def test_turn_on_with_nothing_saved_lights_the_strip(hass, caplog):
    """A controller with no saved effects: the power-on twice, then a colour.

    With no effect to follow the power-on with, a second power-on is the
    command the controller acts on. A colour then has only its own save to
    go first, and is shown once the controller will take another command.
    """
    controller = _Controller(effects=())
    async with _house(hass, controller) as house:
        for point in (0.0, 2.0, 4.5, 7.0, 12.0, 29.0):
            await house.switch_off_and_leave_it()
            await house.to_the_poll_and(point)
            controller.watch()
            await house.clock.until(house.call("turn_on"))
            await house.clock.run(2 * UPDATE_INTERVAL)
            assert controller.lit, controller.story()
            assert controller.ignored == ["on"], controller.story()
            assert _retries(caplog) == 0

        for n, point in enumerate((0.0, 2.0, 4.5, 7.0, 12.0, 29.0)):
            await house.switch_off_and_leave_it()
            await house.to_the_poll_and(point)
            controller.watch()
            colour = RED if n % 2 else GREEN
            await house.clock.until(house.call("turn_on", **{ATTR_HS_COLOR: colour}))
            await house.clock.run(2 * UPDATE_INTERVAL)
            where = f"{point} s into the poll cycle: {controller.story()}"
            assert controller.lit, where
            assert controller.showing == 1, where
            assert controller.pattern["pixels"][0]["color"] == (
                0xFF0000 if n % 2 else 0x00FF00
            ), where
            assert controller.ignored == ["on"], where
            assert controller.untried == [], where
            assert _retries(caplog) == 0, where


@pytest.mark.parametrize("answer_takes", [0.05, 1.5])
async def test_turn_on_works_whatever_the_cloud_takes_to_answer(
    hass, caplog, answer_takes
):
    """The same, against a cloud much quicker and much slower than measured."""
    controller = _Controller()
    async with _house(hass, controller, answer_takes=answer_takes) as house:
        for n, point in enumerate(quarter / 2 for quarter in range(2 * 37)):
            await house.switch_off_and_leave_it()
            await house.to_the_poll_and(point)
            controller.watch()
            brightness = 230 - n % 2 * 60
            data = {ATTR_EFFECT: "NEW YEAR", ATTR_BRIGHTNESS: brightness}
            await house.clock.until(house.call("turn_on", **data))
            await house.clock.run(2 * UPDATE_INTERVAL + 20)
            where = f"{point} s into the poll cycle: {controller.story()}"
            assert controller.lit, where
            assert controller.pattern["brightness"] == brightness, where
            assert controller.ignored == ["on"], where
            assert min(controller.clearances) >= PROVEN_CLEAR, where
            assert controller.untried == [], where
            assert _retries(caplog) == 0, where


async def test_turn_on_soon_after_switching_off_works_too(hass, caplog):
    """Off and on again before any poll has come between: nothing is swallowed.

    A controller that has not been asked to report since it was switched off
    acted on everything at once. The same commands are sent either way, so
    Home Assistant does not have to know which state the controller is in.
    """
    controller = _Controller()
    async with _house(hass, controller) as house:
        for n, pause in enumerate((0.5, 2.0, 5.0, 9.0, 15.0)):
            await house.to_the_poll_and(4.0)
            await house.clock.until(house.call("turn_on"))
            await house.clock.run(8.0)
            await house.clock.until(house.call("turn_off"))
            assert not controller.lit, controller.story()
            await house.clock.run(pause)
            controller.watch()
            brightness = 230 - n % 2 * 60
            data = {ATTR_EFFECT: "VALENTINE'S DAY", ATTR_BRIGHTNESS: brightness}
            await house.clock.until(house.call("turn_on", **data))
            await house.clock.run(UPDATE_INTERVAL)
            where = f"{pause} s after switching off: {controller.story()}"
            assert controller.lit, where
            assert controller.showing == 2, where
            assert controller.pattern["brightness"] == brightness, where
            assert controller.untried == [], where
            await house.switch_off_and_leave_it()
        assert _retries(caplog) == 0


@pytest.mark.parametrize("after", [0.0, 0.5, 2.0, 4.0, 6.5, 10.0])
async def test_what_follows_a_turn_on_closely_is_not_lost(hass, caplog, after):
    """Off again, another effect or a brightness, straight after turning on.

    The controller takes nothing for a few seconds after it is brought on, so
    each of these used to be answered with success and ignored.
    """
    controller = _Controller()
    async with _house(hass, controller) as house:
        await house.switch_off_and_leave_it()
        await house.to_the_poll_and(12.0)
        await house.clock.until(house.call("turn_on"))
        await house.clock.run(after)
        await house.clock.until(house.call("turn_off"))
        await house.clock.run(2 * UPDATE_INTERVAL)
        assert not controller.lit, controller.story()
        assert house.state.state == STATE_OFF

        await house.switch_off_and_leave_it()
        await house.to_the_poll_and(12.0)
        await house.clock.until(house.call("turn_on"))
        await house.clock.run(after)
        await house.clock.until(house.call("turn_on", **{ATTR_EFFECT: "VALENTINE'S DAY"}))
        await house.clock.run(after)
        await house.clock.until(house.call("turn_on", **{ATTR_BRIGHTNESS: 90}))
        await house.clock.run(2 * UPDATE_INTERVAL)
        assert controller.lit, controller.story()
        assert controller.showing == 2, controller.story()
        assert controller.pattern["brightness"] == 90, controller.story()
        assert house.shows == (STATE_ON, "VALENTINE'S DAY", 90)
        assert _retries(caplog) == 0


async def test_turn_on_the_controller_missed_is_put_right(hass, caplog):
    """Something Home Assistant cannot see makes the controller miss a turn-on.

    The Trimlight app asking the controller to report just before the
    automation fires, say. The turn-on then falls where the controller loses
    it, the cloud still answers success, and the strip stays dark. Home
    Assistant used to show it on from then until morning. The next report
    that can say shows it is off, and the turn-on goes out once more.
    """
    controller = _Controller()
    async with _house(hass, controller) as house:
        await house.switch_off_and_leave_it()
        await house.to_the_poll_and(15.0)
        controller.asked_to_report(house.clock.now - 0.31, house.clock.now)
        controller.watch()

        data = {ATTR_EFFECT: "NEW YEAR", ATTR_BRIGHTNESS: 230}
        await house.clock.until(house.call("turn_on", **data))
        assert not controller.lit  # Missed, and Home Assistant cannot know.
        assert house.state.state == STATE_ON

        await house.clock.run(2 * UPDATE_INTERVAL + 30)
        assert controller.lit, controller.story()
        assert controller.showing == 1
        assert controller.pattern["brightness"] == 230
        assert _retries(caplog) == 1
        assert house.shows == (STATE_ON, "NEW YEAR", 230)


async def test_light_switched_off_behind_home_assistants_back_is_still_lit(
    hass, caplog
):
    """Home Assistant takes the light for on, and it has been switched off.

    From the Trimlight app, since the last poll. A brightness then goes out
    as it does to a light that is on, which a controller that is off does
    nothing useful with. The report shows it, and the second try is a
    turn-on from off.
    """
    controller = _Controller()
    async with _house(hass, controller) as house:
        await house.switch_off_and_leave_it()
        await house.to_the_poll_and(12.0)
        await house.clock.until(house.call("turn_on"))
        await house.clock.run(3 * UPDATE_INTERVAL)
        assert house.state.state == STATE_ON

        # Off in the app, and a poll that does not get through to tell.
        await house.to_the_poll_and(5.0)
        controller.use_the_app(house.clock.now)
        house.cloud.reports_lost = True
        await house.clock.run(UPDATE_INTERVAL)
        house.cloud.reports_lost = False
        controller.asked_to_report(house.clock.now - 0.31, house.clock.now)
        assert house.state.state == STATE_ON
        controller.watch()

        await house.clock.run(10.0)
        await house.clock.until(house.call("turn_on", **{ATTR_BRIGHTNESS: 120}))
        await house.clock.run(3 * UPDATE_INTERVAL)

        assert controller.lit, controller.story()
        assert controller.pattern["brightness"] == 120, controller.story()
        assert _retries(caplog) == 1
        assert house.shows == (STATE_ON, "NEW YEAR", 120)


async def test_light_switched_off_elsewhere_comes_back_at_most_once(hass, caplog):
    """The price of the second try, and its limit.

    Switched off in the Trimlight app seconds after Home Assistant turned it
    on, a light looks just like one that never took the turn-on, and is
    turned on once more. Switched off again, it stays off, and Home Assistant
    shows it off.
    """
    controller = _Controller()
    async with _house(hass, controller) as house:
        await house.switch_off_and_leave_it()
        await house.to_the_poll_and(12.0)
        await house.clock.until(house.call("turn_on"))
        await house.clock.run(6.0)
        controller.use_the_app(house.clock.now)

        await house.clock.run(2 * UPDATE_INTERVAL + 10)
        assert controller.lit
        assert _retries(caplog) == 1

        controller.use_the_app(house.clock.now)
        await house.clock.run(4 * UPDATE_INTERVAL)
        assert not controller.lit
        assert _retries(caplog) == 1
        assert house.state.state == STATE_OFF


async def test_home_assistant_sees_a_change_at_the_next_poll(hass):
    """A light switched on elsewhere shows as on one poll later, not two.

    The detail used to be read 0.4 s after the controller was asked to
    report, when the cloud still held the report before, so every change
    made outside Home Assistant took a poll longer to show.
    """
    controller = _Controller()
    async with _house(hass, controller) as house:
        await house.switch_off_and_leave_it()
        await house.to_the_poll_and(10.0)
        # Brought on in the Trimlight app.
        controller.use_the_app(house.clock.now, effect=2)

        await house.to_the_poll_and(5.0)
        assert house.shows == (STATE_ON, "VALENTINE'S DAY", 255)


async def test_unknown_effect_is_refused_without_sending_anything(hass):
    """A turn-on that fails validation leaves the controller, and the poll, alone."""
    controller = _Controller()
    async with _house(hass, controller) as house:
        await house.switch_off_and_leave_it()
        controller.watch()
        with pytest.raises(HomeAssistantError, match="not found"):
            await house.clock.until(house.call("turn_on", **{ATTR_EFFECT: "EASTER"}))
        assert controller.acted == controller.ignored == []
        assert house.state.state == STATE_OFF


@pytest.mark.parametrize("after", [0.5, 3.0, 8.0, 12.0])
async def test_turning_off_is_not_followed_by_a_second_try(hass, caplog, after):
    """Switched off while a second try is on its way, the light stays off.

    The second try waits to get clear of the poll that brought the report,
    and then lights the strip. A turn-off that arrives meanwhile used to
    wait behind it: the strip came on, and went off seven seconds later. Now
    a second try that has not sent anything yet sends nothing, and one that
    has is followed by the turn-off as soon as the controller will take it.
    """
    controller = _Controller()
    async with _house(hass, controller) as house:
        await house.switch_off_and_leave_it()
        await house.to_the_poll_and(15.0)
        controller.asked_to_report(house.clock.now - 0.31, house.clock.now)
        await house.clock.until(house.call("turn_on", **{ATTR_EFFECT: "NEW YEAR"}))
        assert not controller.lit  # Missed, and Home Assistant cannot know.
        for _ in range(4 * 3 * UPDATE_INTERVAL):
            if _retries(caplog):
                break
            await house.clock.run(0.25)
        assert _retries(caplog) == 1

        await house.clock.run(after)
        sent_already = controller.lit
        controller.watch()
        turning_off = house.call("turn_off")
        lit_for = 0.0
        for _ in range(4 * 2 * UPDATE_INTERVAL):
            await house.clock.run(0.25)
            lit_for += 0.25 * controller.lit
        turning_off.result()

        where = f"{after} s after the second try began: {controller.story()}"
        assert not controller.lit, where
        assert house.state.state == STATE_OFF, where
        assert _retries(caplog) == 1, where
        if sent_already:
            # Lit by then: off as soon as the controller takes a command.
            assert lit_for <= DEAF_FOR + 2.5, where
        else:
            assert lit_for == 0.0, where
            assert "view 1" not in controller.acted, where


@pytest.mark.parametrize("gap", [0.5, 12.0])
async def test_turn_off_sent_to_a_light_that_is_off_does_not_cost_the_turn_on(
    hass, caplog, gap
):
    """Off (already), then on: the strip shows what the turn-on asked for.

    A script that switches everything off before setting a scene does this.
    The controller ignores the first command it gets after a request to
    report, whichever it is, so here that is the turn-off and not the
    power-on behind it. The power-on is then acted on, and what follows it
    within five seconds is not: an effect asked for on its own was lost, and
    the strip came on with the one before. No turn-off was sent first in the
    run this controller is modelled on, so this is what its rules imply, not
    something it was seen to do.

    Every kind of turn-on, at every point of the poll cycle.
    """
    turn_ons = (
        ({}, (None, None, None)),
        ({ATTR_EFFECT: "VALENTINE'S DAY"}, (2, None, None)),
        ({ATTR_EFFECT: "NEW YEAR"}, (1, None, None)),
        ({ATTR_EFFECT: "VALENTINE'S DAY", ATTR_BRIGHTNESS: 200}, (2, 200, None)),
        ({ATTR_BRIGHTNESS: 120}, (None, 120, None)),
        ({ATTR_HS_COLOR: RED}, (None, None, 0xFF0000)),
    )
    controller = _Controller()
    async with _house(hass, controller) as house:
        for point in _EVERY_POINT_OF_THE_CYCLE:
            for data, (effect, brightness, colour) in turn_ons:
                await house.switch_off_and_leave_it()
                await house.to_the_poll_and(point)
                controller.watch()
                # With nothing said about it, what the strip last showed.
                named = ATTR_EFFECT in data or ATTR_HS_COLOR in data
                want = effect if named else controller.showing
                await house.clock.until(house.call("turn_off"))
                await house.clock.run(gap)
                asked = house.clock.now
                await house.clock.until(house.call("turn_on", **data))
                took = house.clock.now - asked
                await house.clock.run(2 * UPDATE_INTERVAL + 10)

                where = (
                    f"{data} {gap} s after a turn-off {point} s into the poll"
                    f" cycle: {controller.story()}"
                )
                assert controller.lit, where
                if want is not None:
                    assert controller.showing == want, where
                if brightness is not None:
                    assert controller.pattern["brightness"] == brightness, where
                if colour is not None:
                    assert controller.pattern["pixels"][0]["color"] == colour, where
                assert controller.untried == [], where
                assert _retries(caplog) == 0, where
                assert house.state.state == STATE_ON, where
                assert took < 20, where


# --------------------------------------------------------------------------- #
# The show_pattern action, played against the controller                       #
# --------------------------------------------------------------------------- #


def _own(brightness: int) -> dict[str, Any]:
    """The action's fields for a pattern of one's own."""
    return {
        "colors": ["#0000FF", "#FFC800"],
        "counts": [4, 4],
        "speed": 100,
        "brightness": brightness,
    }


def _own_run(brightness: int) -> dict[str, Any]:
    """What the controller runs once it has taken that pattern."""
    return _Controller.as_run({**BLUE_AND_YELLOW, "brightness": brightness})


def _built_in(brightness: int) -> dict[str, Any]:
    """The action's fields for a built-in animation."""
    return {"builtin": 42, "speed": 100, "brightness": brightness}


def _built_in_run(brightness: int) -> dict[str, Any]:
    return {**CYAN_WAVE, "brightness": brightness}


async def test_pattern_shows_whenever_it_is_asked_for(hass, caplog):
    """The action on a light that is off, wherever in the poll cycle it falls.

    A pattern of one's own and a built-in animation in turn, at a different
    brightness each time, so each one has to arrive. The strip must end up
    lit and showing it: brought on first with the effect it last showed,
    then sent the pattern, with the power-on the controller swallows the
    only command that goes astray, and without a second try.
    """
    controller = _Controller()
    async with _house(hass, controller) as house:
        for n, point in enumerate(_EVERY_POINT_OF_THE_CYCLE):
            await house.switch_off_and_leave_it()
            await house.to_the_poll_and(point)
            controller.watch()
            asked = house.clock.now
            brightness = 230 - n % 3 * 60
            fields, run = (_own, _own_run) if n % 2 else (_built_in, _built_in_run)

            await house.clock.until(house.show_pattern(**fields(brightness)))
            took = house.clock.now - asked
            # Long enough for a second try to have been made, were one needed.
            await house.clock.run(2 * UPDATE_INTERVAL + 10)

            where = f"{point} s into the poll cycle: {controller.story()}"
            assert controller.lit, where
            assert controller.pattern == run(brightness), where
            assert controller.showing is None, where
            assert controller.acted == ["view 1", "on", "pattern"], where
            assert controller.ignored == ["on"], where
            # Never closer behind a poll than the turn-ons that worked.
            assert min(controller.clearances) >= PROVEN_CLEAR, where
            assert controller.untried == [], where
            assert _retries(caplog) == 0, where
            # No effect to name, and the brightness the pattern was sent at.
            assert house.shows == (STATE_ON, None, brightness), where
            # Up to 9 s to get clear of a poll, 7 s for the strip to come on.
            assert took < 20, where


async def test_pattern_with_nothing_saved_shows_too(hass, caplog):
    """A controller with no saved effects: the power-on twice, then the pattern.

    With no effect to bring the strip on with, a second power-on is the
    command the controller acts on, and the pattern follows once it has
    come on.
    """
    controller = _Controller(effects=())
    async with _house(hass, controller) as house:
        for n, point in enumerate((0.0, 2.0, 4.5, 7.0, 12.0, 29.0)):
            await house.switch_off_and_leave_it()
            await house.to_the_poll_and(point)
            controller.watch()
            brightness = 230 - n % 3 * 60
            fields, run = (_own, _own_run) if n % 2 else (_built_in, _built_in_run)

            await house.clock.until(house.show_pattern(**fields(brightness)))
            await house.clock.run(2 * UPDATE_INTERVAL)

            where = f"{point} s into the poll cycle: {controller.story()}"
            assert controller.lit, where
            assert controller.pattern == run(brightness), where
            assert controller.acted == ["on", "on", "pattern"], where
            assert controller.ignored == ["on"], where
            assert controller.untried == [], where
            assert _retries(caplog) == 0, where


async def test_pattern_on_a_light_that_is_on_shows_at_once(hass, caplog):
    """On a lit strip there is nothing to wait for, wherever the poll is."""
    controller = _Controller()
    async with _house(hass, controller) as house:
        await house.switch_off_and_leave_it()
        await house.to_the_poll_and(12.0)
        await house.clock.until(house.call("turn_on"))
        await house.clock.run(2 * UPDATE_INTERVAL)
        assert controller.lit

        for n, point in enumerate((0.0, 0.31, 0.62, 0.92, 2.0, 2.73, 5.0, 12.0, 29.0)):
            await house.to_the_poll_and(point)
            controller.watch()
            asked = house.clock.now
            brightness = 230 - n % 3 * 60
            fields, run = (_own, _own_run) if n % 2 else (_built_in, _built_in_run)

            await house.clock.until(house.show_pattern(**fields(brightness)))
            took = house.clock.now - asked

            where = f"{point} s into the poll cycle: {controller.story()}"
            assert controller.lit, where
            assert controller.pattern == run(brightness), where
            assert controller.acted == ["on", "pattern"], where
            assert controller.ignored == [], where
            assert controller.untried == [], where
            # Two commands, behind a poll's own three requests at the most.
            assert took < 4, where
            # Past the poll that was under way, so that the next is the next.
            await house.clock.run(UPDATE_INTERVAL / 2)

        await house.clock.run(2 * UPDATE_INTERVAL + 10)
        assert _retries(caplog) == 0
        assert house.shows == (STATE_ON, None, brightness)


@pytest.mark.parametrize("after", [0.0, 0.5, 2.0, 4.0, 6.5, 10.0])
async def test_pattern_that_closely_follows_a_turn_on_is_not_lost(
    hass, caplog, after
):
    """A pattern straight after turning on, and what comes straight after one.

    The controller takes nothing for a few seconds after it is brought on,
    and the patterns that showed came 7.6 s after it was, so a pattern asked
    for sooner is held back until then. A pattern from off has left the
    controller that time already: what follows it goes out at once.
    """
    controller = _Controller()
    async with _house(hass, controller) as house:
        await house.switch_off_and_leave_it()
        await house.to_the_poll_and(12.0)
        await house.clock.until(house.call("turn_on"))
        await house.clock.run(after)
        await house.clock.until(house.show_pattern(**_own(200)))
        assert controller.pattern == _own_run(200), controller.story()
        await house.clock.run(after)
        await house.clock.until(house.show_pattern(**_built_in(90)))
        await house.clock.run(2 * UPDATE_INTERVAL)
        assert controller.lit, controller.story()
        assert controller.pattern == _built_in_run(90), controller.story()
        assert house.shows == (STATE_ON, None, 90)

        await house.switch_off_and_leave_it()
        await house.to_the_poll_and(12.0)
        await house.clock.until(house.show_pattern(**_own(200)))
        await house.clock.run(after)
        await house.clock.until(house.call("turn_on", **{ATTR_EFFECT: "VALENTINE'S DAY"}))
        assert controller.showing == 2, controller.story()
        await house.clock.run(after)
        await house.clock.until(house.call("turn_off"))
        await house.clock.run(2 * UPDATE_INTERVAL)
        assert not controller.lit, controller.story()
        assert house.state.state == STATE_OFF

        assert controller.untried == [], controller.story()
        assert _retries(caplog) == 0


async def test_pattern_the_controller_missed_is_put_right(hass, caplog):
    """Something Home Assistant cannot see makes the controller miss the turn-on.

    The Trimlight app asking it to report just before the action is called,
    say. The commands that bring the strip on then fall where the controller
    loses them, and the pattern reaches a controller that is off, which
    takes it and stays dark, with the cloud answering success throughout.
    The next report that can say shows it is off, and it all goes out once
    more.
    """
    controller = _Controller()
    async with _house(hass, controller) as house:
        await house.switch_off_and_leave_it()
        await house.to_the_poll_and(15.0)
        controller.asked_to_report(house.clock.now - 0.31, house.clock.now)
        controller.watch()

        await house.clock.until(house.show_pattern(**_own(200)))
        assert not controller.lit  # Missed, and Home Assistant cannot know.
        assert controller.pattern == _own_run(200)  # Taken, and not shown.
        assert house.state.state == STATE_ON

        await house.clock.run(2 * UPDATE_INTERVAL + 30)
        assert controller.lit, controller.story()
        assert controller.pattern == _own_run(200), controller.story()
        assert controller.untried == [], controller.story()
        assert _retries(caplog) == 1
        assert house.shows == (STATE_ON, None, 200)


async def test_pattern_for_a_light_switched_off_behind_home_assistants_back(
    hass, caplog
):
    """Home Assistant takes the light for on, and it has been switched off.

    From the Trimlight app, since the last poll. The pattern then goes out
    as it does to a light that is on, and a controller that is off does not
    show one. The report shows it, and the second try brings the strip on
    first.
    """
    controller = _Controller()
    async with _house(hass, controller) as house:
        await house.switch_off_and_leave_it()
        await house.to_the_poll_and(12.0)
        await house.clock.until(house.call("turn_on"))
        await house.clock.run(3 * UPDATE_INTERVAL)
        assert house.state.state == STATE_ON

        # Off in the app, and a poll that does not get through to tell.
        await house.to_the_poll_and(5.0)
        controller.use_the_app(house.clock.now)
        house.cloud.reports_lost = True
        await house.clock.run(UPDATE_INTERVAL)
        house.cloud.reports_lost = False
        controller.asked_to_report(house.clock.now - 0.31, house.clock.now)
        assert house.state.state == STATE_ON
        controller.watch()

        await house.clock.run(10.0)
        await house.clock.until(house.show_pattern(**_built_in(120)))
        assert not controller.lit
        await house.clock.run(3 * UPDATE_INTERVAL)

        assert controller.lit, controller.story()
        assert controller.pattern == _built_in_run(120), controller.story()
        assert controller.untried == [], controller.story()
        assert _retries(caplog) == 1
        assert house.shows == (STATE_ON, None, 120)


@pytest.mark.parametrize("gap", [0.5, 12.0])
async def test_turn_off_sent_to_a_light_that_is_off_does_not_cost_the_pattern(
    hass, caplog, gap
):
    """Off (already), then the pattern: the strip shows it all the same.

    The turn-off is then the command the controller ignores. The power-on
    behind it is acted on, and the effect that was to bring the strip on
    falls in the seconds the controller takes nothing. The pattern goes out
    seven seconds and a power-on later either way, to a strip that has come
    on. As with the other turn-ons, this is what the controller's rules
    imply: no turn-off was sent first in the runs it is modelled on.
    """
    controller = _Controller()
    async with _house(hass, controller) as house:
        for n, point in enumerate(_EVERY_POINT_OF_THE_CYCLE):
            await house.switch_off_and_leave_it()
            await house.to_the_poll_and(point)
            controller.watch()
            brightness = 230 - n % 3 * 60
            fields, run = (_own, _own_run) if n % 2 else (_built_in, _built_in_run)
            await house.clock.until(house.call("turn_off"))
            await house.clock.run(gap)
            asked = house.clock.now
            await house.clock.until(house.show_pattern(**fields(brightness)))
            took = house.clock.now - asked
            await house.clock.run(2 * UPDATE_INTERVAL + 10)

            where = (
                f"a pattern {gap} s after a turn-off {point} s into the poll"
                f" cycle: {controller.story()}"
            )
            assert controller.lit, where
            assert controller.pattern == run(brightness), where
            assert controller.untried == [], where
            assert _retries(caplog) == 0, where
            assert house.shows == (STATE_ON, None, brightness), where
            assert took < 20, where


# --------------------------------------------------------------------------- #
# The pattern designer's actions, played against the controller                #
# --------------------------------------------------------------------------- #


def _named(controller: _Controller, name: str) -> list[int]:
    """Return the ids of the effects the controller keeps under a name."""
    return [i for i, e in controller.effects.items() if e["name"] == name]


async def test_pattern_is_saved_and_shown_whenever_it_is_asked_for(hass, caplog):
    """``save_pattern`` on a light that is off, wherever in the poll cycle it falls.

    The first call makes the effect and every later one changes it, at a
    different brightness each time, so each save has to arrive. The strip
    must end up lit and showing the saved effect: brought on first, then
    sent the save and the command that shows it, with the power-on the
    controller swallows the only command that goes astray, without a second
    try, and with one effect of that name on the controller at the end.
    """
    controller = _Controller()
    async with _house(hass, controller) as house:
        for n, point in enumerate(_EVERY_POINT_OF_THE_CYCLE):
            await house.switch_off_and_leave_it()
            await house.to_the_poll_and(point)
            controller.watch()
            asked = house.clock.now
            brightness = 230 - n % 3 * 60

            await house.clock.until(
                house.action(SERVICE_SAVE_PATTERN, name="Game Day", **_own(brightness))
            )
            took = house.clock.now - asked
            # Long enough for a second try to have been made, were one needed.
            await house.clock.run(2 * UPDATE_INTERVAL + 10)

            where = f"{point} s into the poll cycle: {controller.story()}"
            assert _named(controller, "Game Day") == [3], where
            assert controller.lit, where
            assert controller.showing == 3, where
            assert controller.pattern == _own_run(brightness), where
            # Brought on with what it last showed, which is the pattern
            # itself from the second go on.
            assert controller.acted == [
                "view 3" if n else "view 1", "on", f"save 3 at {brightness}", "view 3",
            ], where
            assert controller.ignored == ["on"], where
            # Never closer behind a poll than the turn-ons that worked.
            assert min(controller.clearances) >= PROVEN_CLEAR, where
            assert controller.untried == [], where
            assert _retries(caplog) == 0, where
            assert house.shows == (STATE_ON, "Game Day", brightness), where
            assert house.effect_list == ["NEW YEAR", "VALENTINE'S DAY", "Game Day"], where
            # Up to 9 s to get clear of a poll, 7 s for the strip to come on.
            assert took < 20, where

        assert "may not have stored" not in caplog.text


async def test_new_pattern_the_controller_lost_is_saved_at_the_second_try(hass, caplog):
    """The strip is not brought on with a pattern the controller may not have.

    The Trimlight app asks the controller to report while the strip is
    coming on, which Home Assistant cannot see. The power-on, the save and
    the command that shows the effect are then all lost, with the cloud
    answering each with success, and the save with an id for an effect the
    controller does not have. The next report shows the controller off, and
    it all goes out once more. Nothing but Home Assistant's own save says
    that the pattern exists, and an effect the controller does not have
    lights nothing: so the second try brings the strip on with a second
    power-on in its place, and the save then reaches a controller that is on.
    """
    controller = _Controller()
    async with _house(hass, controller) as house:
        await house.switch_off_and_leave_it()
        await house.to_the_poll_and(12.0)
        controller.watch()

        saving = house.action(SERVICE_SAVE_PATTERN, name="Game Day", **_own(200))
        for _ in range(200):
            if controller.lit:
                break
            await house.clock.run(0.25)
        assert controller.lit, controller.story()
        await house.clock.run(3.0)
        controller.asked_to_report(house.clock.now - 0.31, house.clock.now)
        await house.clock.until(saving)
        assert not controller.lit, controller.story()
        # Lost, and answered with an id all the same.
        assert _named(controller, "Game Day") == [], controller.story()
        assert house.shows == (STATE_ON, "Game Day", 200)

        controller.watch()
        await house.clock.run(2 * UPDATE_INTERVAL + 30)
        assert controller.lit, controller.story()
        assert _named(controller, "Game Day") == [3], controller.story()
        assert controller.showing == 3, controller.story()
        assert controller.pattern == _own_run(200), controller.story()
        assert controller.acted == [
            "on", "on", "save 3 at 200", "view 3",
        ], controller.story()
        assert controller.untried == [], controller.story()
        assert _retries(caplog) == 1
        assert house.shows == (STATE_ON, "Game Day", 200)

        await house.clock.run(3 * UPDATE_INTERVAL)
        assert house.effect_list == ["NEW YEAR", "VALENTINE'S DAY", "Game Day"]
        assert "may not have stored" not in caplog.text


async def test_pattern_is_saved_on_a_light_that_is_on_at_once(hass, caplog):
    """On a lit strip there is nothing to wait for, wherever the poll is.

    Two patterns saved in turn, each over itself from the second time on.
    The effect list has each from the moment it is saved, through the
    seconds the controller's own list takes to catch up, and never twice.
    """
    controller = _Controller()
    async with _house(hass, controller) as house:
        await house.switch_off_and_leave_it()
        await house.to_the_poll_and(12.0)
        await house.clock.until(house.call("turn_on"))
        await house.clock.run(2 * UPDATE_INTERVAL)
        assert controller.lit

        saved: dict[str, int] = {}
        saved_at: dict[str, int] = {}
        for n, point in enumerate((0.0, 0.31, 0.62, 0.92, 2.0, 2.73, 5.0, 12.0, 29.0)):
            await house.to_the_poll_and(point)
            controller.watch()
            asked = house.clock.now
            brightness = 230 - n % 3 * 60
            name, fields, run = (
                ("Game Day", _own, _own_run) if n % 2 else ("Aurora", _built_in, _built_in_run)
            )
            # A new effect gets the next id; saved again, it keeps its own.
            effect_id = saved.setdefault(name, 3 + len(saved))
            saved_at[name] = brightness

            await house.clock.until(
                house.action(SERVICE_SAVE_PATTERN, name=name, **fields(brightness))
            )
            took = house.clock.now - asked

            where = f"{point} s into the poll cycle: {controller.story()}"
            assert _named(controller, name) == [effect_id], where
            assert controller.showing == effect_id, where
            assert controller.pattern == run(brightness), where
            assert controller.acted == [
                "on", f"save {effect_id} at {brightness}", f"view {effect_id}",
            ], where
            assert controller.ignored == [], where
            assert controller.untried == [], where
            assert house.shows == (STATE_ON, name, brightness), where
            assert house.effect_list.count(name) == 1, where
            # Three commands, behind a poll's own three requests at the most.
            assert took < 5, where
            # Past the poll that was under way, so that the next is the next.
            await house.clock.run(UPDATE_INTERVAL / 2)

        await house.clock.run(3 * UPDATE_INTERVAL + 10)
        assert _retries(caplog) == 0
        assert house.effect_list == ["NEW YEAR", "VALENTINE'S DAY", "Aurora", "Game Day"]
        assert "may not have stored" not in caplog.text
        described = {p["name"]: p for p in (await house.patterns())["patterns"]}
        assert described["Game Day"] == {
            "name": "Game Day", "colors": ["#0000FF", "#FFC800"], "counts": [4, 4],
            "mode": 0, "speed": 100, "brightness": saved_at["Game Day"],
            "in_use": False, "snow": False, "lightning": False,
        }
        assert described["Aurora"] == {
            "name": "Aurora", "builtin": 42, "pixel_len": 10, "reverse": False,
            "speed": 100, "brightness": saved_at["Aurora"], "in_use": False,
            "snow": False, "lightning": False,
        }


async def test_brightness_and_effect_changes_work_on_a_saved_pattern(hass, caplog):
    """A saved pattern is an effect like any other from the moment it is saved.

    The brightness slider saves into it, by the id the save came back with,
    before the controller's own list has it. Picking another effect and then
    the pattern again shows it at that brightness.
    """
    controller = _Controller()
    async with _house(hass, controller) as house:
        await house.switch_off_and_leave_it()
        await house.to_the_poll_and(12.0)
        await house.clock.until(
            house.action(SERVICE_SAVE_PATTERN, name="Game Day", **_own(200))
        )
        await house.clock.until(house.call("turn_on", **{ATTR_BRIGHTNESS: 90}))
        assert controller.pattern == _own_run(90), controller.story()
        await house.clock.until(house.call("turn_on", **{ATTR_EFFECT: "NEW YEAR"}))
        assert controller.showing == 1, controller.story()
        await house.clock.until(house.call("turn_on", **{ATTR_EFFECT: "Game Day"}))
        await house.clock.run(3 * UPDATE_INTERVAL)

        assert controller.showing == 3, controller.story()
        assert controller.pattern == _own_run(90), controller.story()
        assert _named(controller, "Game Day") == [3]
        assert controller.untried == [], controller.story()
        assert _retries(caplog) == 0
        assert house.shows == (STATE_ON, "Game Day", 90)


async def test_effect_is_deleted_and_seen_gone_wherever_the_poll_is(hass, caplog):
    """``delete_pattern`` at every point of the poll cycle, on a strip that is lit.

    Each delete has to reach the controller the way the lab's own did: no
    closer than five seconds behind another command, and with no request to
    report in the five seconds after it, the poll's included. The call
    returns once the controller's list no longer has the effect, which is
    when Home Assistant's own stops having it, and nothing about the strip
    changes.
    """
    points = _EVERY_POINT_OF_THE_CYCLE[::3]
    spares = [
        _custom_effect(10 + n, f"SPARE {n}", [0x00FF00], 255) for n in range(len(points))
    ]
    controller = _Controller(effects=(NEW_YEAR, VALENTINES_DAY, *spares))
    async with _house(hass, controller) as house:
        await house.switch_off_and_leave_it()
        await house.to_the_poll_and(12.0)
        await house.clock.until(house.call("turn_on"))
        await house.clock.run(2 * UPDATE_INTERVAL)
        assert controller.lit

        for n, point in enumerate(points):
            await house.to_the_poll_and(point)
            controller.watch()
            asked = house.clock.now

            await house.clock.until(
                house.action(SERVICE_DELETE_PATTERN, name=f"SPARE {n}")
            )
            took = house.clock.now - asked

            where = f"{point} s into the poll cycle: {controller.story()}"
            assert 10 + n not in controller.effects, where
            assert controller.acted == [f"delete {10 + n}"], where
            assert controller.ignored == [], where
            assert controller.untried == [], where
            assert f"SPARE {n}" not in house.effect_list, where
            assert (await house.patterns())["problem"] is None, where
            assert controller.lit and controller.showing == 1, where
            # The wait for the list, which lags a delete, twice over.
            assert took < 25, where
            # Past the poll that was under way, so that the next is the next.
            await house.clock.run(UPDATE_INTERVAL / 2)

        await house.clock.run(2 * UPDATE_INTERVAL)
        assert house.effect_list == ["NEW YEAR", "VALENTINE'S DAY"]
        assert house.shows == (STATE_ON, "NEW YEAR", 171)
        assert "still lists" not in caplog.text


@pytest.mark.parametrize("after", [0.0, 0.5, 2.0, 4.0, 6.5, 10.0])
async def test_delete_that_closely_follows_another_command_is_not_lost(
    hass, caplog, after
):
    """A delete straight after a command, and what comes straight after one.

    The pattern designer sends them close together: a pattern is shown and
    the effect it took the place of deleted, or one effect deleted after
    another, and the light switched off behind it.
    """
    spares = [_custom_effect(10 + n, f"SPARE {n}", [0x00FF00], 255) for n in range(2)]
    controller = _Controller(effects=(NEW_YEAR, VALENTINES_DAY, *spares))
    async with _house(hass, controller) as house:
        await house.switch_off_and_leave_it()
        await house.to_the_poll_and(12.0)
        await house.clock.until(house.call("turn_on", **{ATTR_EFFECT: "SPARE 0"}))
        await house.clock.run(after)
        await house.clock.until(house.show_pattern(**_own(200)))
        await house.clock.run(after)
        first = house.action(SERVICE_DELETE_PATTERN, name="SPARE 0")
        second = house.action(SERVICE_DELETE_PATTERN, name="SPARE 1")
        off = house.call("turn_off")
        await house.clock.until(first)
        await house.clock.until(second)
        await house.clock.until(off)
        await house.clock.run(2 * UPDATE_INTERVAL)

        assert sorted(controller.effects) == [1, 2], controller.story()
        assert not controller.lit, controller.story()
        assert controller.untried == [], controller.story()
        assert house.effect_list == ["NEW YEAR", "VALENTINE'S DAY"]
        assert house.state.state == STATE_OFF
        assert _retries(caplog) == 0


async def test_delete_the_controller_missed_is_reported_and_can_be_repeated(
    hass, caplog
):
    """Home Assistant takes the light for on, and it has been switched off.

    From the Trimlight app, since the last poll. A controller that is off
    does not carry a delete out, and the cloud answers success all the same.
    The list says so: the call fails, the effect is still in the effect
    list, and the light is shown off, as the same report has it. Lit again,
    the effect is deleted.
    """
    spare = _custom_effect(10, "SPARE", [0x00FF00], 255)
    controller = _Controller(effects=(NEW_YEAR, VALENTINES_DAY, spare))
    async with _house(hass, controller) as house:
        await house.switch_off_and_leave_it()
        await house.to_the_poll_and(12.0)
        await house.clock.until(house.call("turn_on"))
        await house.clock.run(3 * UPDATE_INTERVAL)
        assert house.state.state == STATE_ON

        await house.to_the_poll_and(5.0)
        controller.use_the_app(house.clock.now)
        with pytest.raises(HomeAssistantError, match="still lists 'SPARE'"):
            await house.clock.until(house.action(SERVICE_DELETE_PATTERN, name="SPARE"))

        assert 10 in controller.effects
        assert "SPARE" in house.effect_list
        assert house.state.state == STATE_OFF
        assert (await house.patterns())["problem"] is None

        await house.clock.run(UPDATE_INTERVAL)
        await house.clock.until(house.call("turn_on"))
        await house.clock.run(2 * UPDATE_INTERVAL)
        controller.watch()
        await house.clock.until(house.action(SERVICE_DELETE_PATTERN, name="SPARE"))
        assert 10 not in controller.effects, controller.story()
        assert controller.untried == [], controller.story()
        assert house.effect_list == ["NEW YEAR", "VALENTINE'S DAY"]


async def test_saved_pattern_can_be_deleted_and_saved_again(hass, caplog):
    """The designer's whole round: save, show something else, delete, save anew.

    The pattern deleted seconds after it was saved is found by the id the
    save came back with, and the name is free again once the list has shown
    the effect gone, so the second save makes a new effect and no twin.
    """
    controller = _Controller()
    async with _house(hass, controller) as house:
        await house.switch_off_and_leave_it()
        await house.to_the_poll_and(12.0)
        await house.clock.until(
            house.action(SERVICE_SAVE_PATTERN, name="Game Day", **_own(200))
        )
        assert _named(controller, "Game Day") == [3]
        await house.clock.until(house.call("turn_on", **{ATTR_EFFECT: "NEW YEAR"}))
        await house.clock.until(house.action(SERVICE_DELETE_PATTERN, name="Game Day"))
        assert _named(controller, "Game Day") == [], controller.story()
        assert house.effect_list == ["NEW YEAR", "VALENTINE'S DAY"]

        await house.clock.until(
            house.action(SERVICE_SAVE_PATTERN, name="Game Day", **_built_in(120))
        )
        await house.clock.run(3 * UPDATE_INTERVAL)

        assert len(_named(controller, "Game Day")) == 1, controller.story()
        assert controller.pattern == _built_in_run(120), controller.story()
        assert controller.untried == [], controller.story()
        assert house.effect_list == ["NEW YEAR", "VALENTINE'S DAY", "Game Day"]
        assert house.shows == (STATE_ON, "Game Day", 120)
        assert _retries(caplog) == 0
