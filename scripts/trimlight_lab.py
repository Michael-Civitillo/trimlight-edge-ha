#!/usr/bin/env python3
"""Trimlight Edge turn-on lab.

Finds out which cloud commands light a Trimlight Edge controller from off and
which leave it dark, by running a few hundred controlled experiments against
the controller and reading back what it reports after each one.

It talks to the Trimlight cloud directly, not through Home Assistant, so every
trial is an exact, timed command sequence. Nothing but Python 3.9+ is needed.

    python3 trimlight_lab.py                 # the full run (about 7 hours)
    python3 trimlight_lab.py --quick         # a shorter run (2 to 3 hours)
    python3 trimlight_lab.py --deep          # the longest run (12 hours or more)
    python3 trimlight_lab.py --detach        # keep running after the terminal closes
    python3 trimlight_lab.py --resume DIR    # continue an interrupted run
    python3 trimlight_lab.py --cleanup DIR   # only undo what a run left behind
    python3 trimlight_lab.py --report DIR    # write a run's report again from its records
    python3 trimlight_lab.py --selftest      # check this script against simulated controllers

Credentials are the Trimlight Client ID and Client Secret. Inside Home Assistant
they are read from the integration's own storage; elsewhere the script asks for
them (or takes TRIMLIGHT_CLIENT_ID / TRIMLIGHT_CLIENT_SECRET). They are never
printed and never written to disk, and the device id is masked in every file.

What the run changes on the controller, and puts back when it ends (also on
Ctrl-C):
  * it switches the lights on and off, and selects saved effects;
  * it creates up to three effects named "LAB ..." and deletes them again;
  * it changes the brightness of effects Home Assistant has already been
    saving (the effect being investigated and "HA Color"), then restores it.
The cloud answers "success" to a command whether or not the controller carries
it out, so each thing put back is checked in the controller's effect list and
sent again when it is not there. Whatever could not be put back is named at
the end, with the --cleanup command that finishes the job.

Everything it sees goes into a new folder next to where it was started: a
readable report.md, and a zip of the raw records to attach to an issue.
"""

from __future__ import annotations

import argparse
import base64
import copy
import getpass
import hashlib
import hmac
import json
import os
import random
import shutil
import signal
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from datetime import datetime, timedelta, timezone

VERSION = "1.2"

# TRIMLIGHT_LAB_API and TRIMLIGHT_LAB_SPEED exist for testing this script
# against a stand-in for the cloud; neither is of use on a real controller.
API_BASE_URL = os.environ.get("TRIMLIGHT_LAB_API") or "https://trimlight.ledhue.com/trimlight"

# The same spacing the Home Assistant integration leaves between requests.
# The cloud answers error 20000 to requests sent closer together.
SPACING = 0.3
READ_SPACING = 0.4
HTTP_TIMEOUT = 10.0

SWITCH_OFF, SWITCH_MANUAL, SWITCH_TIMER = 0, 1, 2

AUTH_CODES = frozenset({10001, 10002, 12001})
RATE_LIMIT_CODE = 20000
UNPARSEABLE_CODE = 12006

HA_COLOR_NAME = "HA Color"
# Effects named by the automation under investigation. Always tested when the
# controller has them; otherwise the effect it was last showing is used.
FOCUS_NAMES = ("NEW YEAR",)

LAB_COPY = "LAB COPY"  # an API-created twin of one of the user's own effects
LAB_COLOR = "LAB COLOR"  # an API-created solid colour, shaped like "HA Color"
LAB_CAT2 = "LAB CAT2"  # the same, saved with category 2 if the cloud allows it
LAB_NAMES = (LAB_COPY, LAB_COLOR, LAB_CAT2)
MAX_EFFECTS = 60
MAX_PIXEL_ENTRIES = 30

# Brightness values the save experiments alternate between. 230 is what the
# automation under investigation asks for.
BRIGHT_A, BRIGHT_B = 230, 205

# Putting things back: how often a change is sent before giving up on it, how
# long the controller is left alone after one, and how long the effect list is
# given to show it. The list ran up to ten seconds behind a real controller.
TIDY_TRIES = 3
TIDY_GAP = 5.0
TIDY_WAIT = 16.0

OBS_FROM_OFF = (3, 8, 15, 30, 50, 75, 100)
OBS_WHILE_ON = (3, 8, 15, 30, 45)
OBS_QUIET = (100, 107)
DWELL_OFF = 25.0
DWELL_ON = 12.0


class Abort(Exception):
    """Stop the run in an orderly way: clean up, write the report, explain."""


# --------------------------------------------------------------------------- #
# Console                                                                      #
# --------------------------------------------------------------------------- #


class Console:
    """Prints to the terminal and keeps a copy in the run folder.

    Writes never raise: a multi-hour run must survive its terminal closing.
    """

    def __init__(self):
        self._fh = None
        self.quiet = False

    def attach(self, path):
        self._fh = open(path, "a", encoding="utf-8")

    def say(self, text=""):
        if not self.quiet:
            try:
                print(text, flush=True)
            except (OSError, ValueError):
                pass
        if self._fh is not None:
            try:
                self._fh.write(text + "\n")
                self._fh.flush()
            except (OSError, ValueError):
                pass


OUT = Console()
say = OUT.say


def fmt_dur(seconds):
    seconds = int(max(0, seconds))
    hours, rest = divmod(seconds, 3600)
    minutes = rest // 60
    if hours:
        return "%dh%02dm" % (hours, minutes)
    if minutes:
        return "%dm" % minutes
    return "%ds" % seconds


def mask_id(value):
    text = str(value or "")
    return "…" + text[-4:] if len(text) > 4 else "…"


def jdump(obj):
    return json.dumps(obj, separators=(",", ":"), sort_keys=True, default=str)


# --------------------------------------------------------------------------- #
# Clocks                                                                       #
# --------------------------------------------------------------------------- #


class RealClock:
    def __init__(self, speed=1.0):
        self._speed = speed
        self._wall0 = time.time()
        self._mono0 = time.monotonic()

    def now(self):
        return time.monotonic() * self._speed

    def wall(self):
        return self._wall0 + (time.monotonic() - self._mono0) * self._speed

    def sleep(self, seconds):
        if seconds > 0:
            time.sleep(seconds / self._speed)


class VirtualClock:
    """A clock the simulator advances instantly, so hours take milliseconds."""

    def __init__(self, wall_start=1796666400.0):
        self._t = 1000000.0
        self._wall_start = wall_start - self._t

    def now(self):
        return self._t

    def wall(self):
        return self._wall_start + self._t

    def sleep(self, seconds):
        if seconds > 0:
            self._t += seconds


# --------------------------------------------------------------------------- #
# HTTP transport                                                               #
# --------------------------------------------------------------------------- #


class Reply:
    """The outcome of one API call, whether or not the cloud answered."""

    def __init__(self, ok=False, code=None, desc=None, payload=None, ms=0,
                 attempts=1, error=None, sent_at=0.0, done_at=0.0, http=None):
        self.ok = ok
        self.code = code
        self.desc = desc
        self.payload = payload
        self.ms = ms
        self.attempts = attempts
        self.error = error
        self.sent_at = sent_at
        self.done_at = done_at
        self.http = http

    def problem(self):
        if self.ok:
            return None
        if self.error:
            return self.error
        return "error %s (%s)" % (self.code, self.desc or "no description")


def _describe(err):
    return str(err) or type(err).__name__


class HttpTransport:
    """Signs and sends requests the way the Home Assistant integration does."""

    def __init__(self, client_id, client_secret, clock, base_url=API_BASE_URL):
        self._id = client_id
        self._secret = client_secret
        self.clock = clock
        self.base = base_url.rstrip("/")
        self._last_end = -1e12
        self._ctx = ssl.create_default_context()
        self._ca_files = self._ca_candidates()

    @staticmethod
    def _ca_candidates():
        """CA bundles to fall back on when Python ships without one.

        The python.org macOS installer has no certificates until its
        "Install Certificates" step is run. Verification is never disabled.
        """
        found = []
        try:
            import certifi  # type: ignore

            found.append(certifi.where())
        except Exception:  # noqa: S110 - optional dependency, any failure means "absent"
            pass
        for path in ("/etc/ssl/cert.pem", "/private/etc/ssl/cert.pem",
                     "/etc/ssl/certs/ca-certificates.crt"):
            if os.path.exists(path):
                found.append(path)
        return found

    def _next_ca(self):
        while self._ca_files:
            path = self._ca_files.pop(0)
            try:
                self._ctx = ssl.create_default_context(cafile=path)
            except (OSError, ssl.SSLError):
                continue
            return True
        return False

    def _headers(self):
        timestamp = int(time.time() * 1000)
        message = "Trimlight|%s|%d" % (self._id, timestamp)
        digest = hmac.new(self._secret.encode(), message.encode(), hashlib.sha256).digest()
        return {
            "authorization": base64.b64encode(digest).decode(),
            "S-ClientId": self._id,
            "S-Timestamp": str(timestamp),
            "Content-Type": "application/json",
        }

    def _once(self, method, path, body):
        """One HTTP exchange. Returns (data, error text, retryable, http status)."""
        request = urllib.request.Request(  # noqa: S310 - fixed https base URL
            self.base + path,
            data=json.dumps(body).encode("utf-8"),
            headers=self._headers(),
            method=method,
        )
        try:
            with urllib.request.urlopen(  # noqa: S310
                request, timeout=HTTP_TIMEOUT, context=self._ctx
            ) as response:
                raw = response.read()
        except urllib.error.HTTPError as err:
            return None, "HTTP %d" % err.code, err.code >= 500 or err.code == 429, err.code
        except urllib.error.URLError as err:
            reason = err.reason
            if isinstance(reason, ssl.SSLCertVerificationError) and self._next_ca():
                return self._once(method, path, body)
            return None, _describe(reason), True, None
        except (OSError, ValueError) as err:
            # socket timeouts and dropped connections are OSError subclasses.
            return None, _describe(err), isinstance(err, OSError), None
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:
            return None, "the cloud's answer was not JSON", False, None
        if not isinstance(data, dict):
            return None, "the cloud's answer was not an object", False, None
        return data, None, False, 200

    def send(self, method, path, body, attempts=3, gap=SPACING):
        """Send one request, at least ``gap`` seconds after the previous answer.

        Transient transport failures are retried with the integration's own
        backoff; API result codes never are.
        """
        tries = 0
        first_sent = None
        while True:
            wait = self._last_end + gap - self.clock.now()
            if wait > 0:
                self.clock.sleep(wait)
            sent = self.clock.now()
            if first_sent is None:
                first_sent = sent
            data, error, retryable, http = self._once(method, path, body)
            self._last_end = self.clock.now()
            tries += 1
            ms = int((self._last_end - sent) * 1000)
            if data is not None:
                code = data.get("code")
                return Reply(ok=code == 0, code=code, desc=data.get("desc"),
                             payload=data.get("payload"), ms=ms, attempts=tries,
                             sent_at=first_sent, done_at=self._last_end, http=http)
            if not retryable or tries >= attempts:
                return Reply(error=error, ms=ms, attempts=tries, sent_at=first_sent,
                             done_at=self._last_end, http=http)
            self.clock.sleep(0.5 * 2 ** (tries - 1))
            gap = SPACING


# --------------------------------------------------------------------------- #
# Journal: everything the run sees, written as it happens                      #
# --------------------------------------------------------------------------- #


class Journal:
    def __init__(self, run_dir, clock, tz):
        self.dir = run_dir
        self.clock = clock
        self.tz = tz
        self._events = self._append(os.path.join(run_dir, "events.jsonl"))
        self._trials = self._append(os.path.join(run_dir, "trials.jsonl"))

    @staticmethod
    def _append(path):
        """Open for appending, starting on a fresh line after a crash mid-write."""
        try:
            with open(path, "rb") as handle:
                handle.seek(-1, os.SEEK_END)
                torn = handle.read(1) != b"\n"
        except OSError:  # no file yet, or an empty one
            torn = False
        handle = open(path, "a", encoding="utf-8")
        if torn:
            handle.write("\n")
        return handle

    def stamp(self):
        return datetime.fromtimestamp(self.clock.wall(), self.tz).isoformat(timespec="milliseconds")

    def event(self, _event, **data):
        data["k"] = _event
        data["t"] = self.stamp()
        self._write(self._events, data)

    def trial(self, record):
        self._write(self._trials, record)

    @staticmethod
    def _write(handle, obj):
        try:
            handle.write(jdump(obj) + "\n")
            handle.flush()
        except (OSError, ValueError):
            pass

    def save_json(self, name, obj):
        """Write a JSON file atomically, so a crash never leaves half a file."""
        path = os.path.join(self.dir, name)
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(obj, handle, indent=1, sort_keys=True, default=str)
            os.replace(tmp, path)
        except OSError:
            pass


def scrub(obj):
    """Remove identifiers from anything about to be written to disk."""
    if isinstance(obj, dict):
        return {
            key: scrub(value)
            for key, value in obj.items()
            if key not in ("deviceId", "currentDate")
        }
    if isinstance(obj, list):
        return [scrub(item) for item in obj]
    return obj


# --------------------------------------------------------------------------- #
# The cloud API                                                                #
# --------------------------------------------------------------------------- #


class Cloud:
    """The API calls the integration makes, plus preview and delete."""

    def __init__(self, transport, clock, journal, tz):
        self.transport = transport
        self.clock = clock
        self.journal = journal
        self.tz = tz
        self.device_id = None
        self.calls = 0

    def current_date(self):
        """The date block the API wants. It sets the controller's own clock,
        which runs its timers, so it has to be the home's local time."""
        now = datetime.fromtimestamp(self.clock.wall(), self.tz)
        return {
            "year": now.year - 2000,
            "month": now.month,
            "day": now.day,
            "weekday": now.isoweekday() % 7 + 1,  # API: Sunday=1 … Saturday=7
            "hours": now.hour,
            "minutes": now.minute,
            "seconds": now.second,
        }

    def call(self, op, method, path, body, attempts=3, gap=SPACING, quiet=False):
        reply = self.transport.send(method, path, body, attempts=attempts, gap=gap)
        self.calls += 1
        logged = None if quiet else scrub(body.get("payload"))
        self.journal.event("api", op=op, body=logged, code=reply.code, desc=reply.desc,
                           ms=reply.ms, tries=reply.attempts, err=reply.error)
        if reply.code in AUTH_CODES or reply.http in (401, 403):
            raise Abort(
                "Trimlight rejected the Client ID / Client Secret (%s). Check them"
                " and start again." % reply.problem()
            )
        return reply

    def devices(self):
        return self.call("devices", "GET", "/v1/oauth/resources/devices", {"page": 0})

    def notify(self, gap=READ_SPACING):
        body = {"deviceId": self.device_id, "currentDate": self.current_date()}
        return self.call("notify", "GET", "/v1/oauth/resources/device/notify-update-shadow",
                         body, attempts=1, gap=gap, quiet=True)

    def get(self, gap=READ_SPACING):
        body = {"deviceId": self.device_id, "currentDate": self.current_date()}
        reply = None
        for attempt in range(3):
            reply = self.call("get", "POST", "/v1/oauth/resources/device/get", body,
                              gap=gap, quiet=True)
            if reply.code != RATE_LIMIT_CODE:
                break
            self.clock.sleep(2.0 * (attempt + 1))
        return reply

    def switch(self, state, gap=SPACING):
        return self.call("switch", "POST", "/v1/oauth/resources/device/update",
                         {"deviceId": self.device_id, "payload": {"switchState": state}}, gap=gap)

    def view(self, effect_id, gap=SPACING):
        return self.call("view", "POST", "/v1/oauth/resources/device/effect/view",
                         {"deviceId": self.device_id, "payload": {"id": effect_id}}, gap=gap)

    def save(self, payload, gap=SPACING):
        # A create is never retried: a timed-out create may have landed, and a
        # second one would leave a duplicate effect on the controller.
        creating = payload.get("id", -1) in (-1, None)
        return self.call("save", "POST", "/v1/oauth/resources/device/effect/save",
                         {"deviceId": self.device_id, "payload": payload},
                         attempts=1 if creating else 3, gap=gap)

    def preview(self, payload, gap=SPACING):
        return self.call("preview", "POST", "/v1/oauth/resources/device/effect/preview",
                         {"deviceId": self.device_id, "payload": payload}, gap=gap)

    def delete(self, effect_id, gap=SPACING):
        return self.call("delete", "POST", "/v1/oauth/resources/device/effect/delete",
                         {"deviceId": self.device_id, "payload": {"id": effect_id}}, gap=gap)


# --------------------------------------------------------------------------- #
# Effects                                                                      #
# --------------------------------------------------------------------------- #

SAVE_KEYS = ("id", "name", "mode", "speed", "pixelLen", "reverse", "pixels")


def effect_category(effect):
    """The category to send for an effect, from its shape (as the integration does)."""
    has_pixels = bool(effect.get("pixels"))
    has_len = effect.get("pixelLen") is not None
    if has_pixels and not has_len:
        return 1
    if has_len and not has_pixels:
        return 0
    return effect.get("category")


def lit_entries(effect):
    """The pixel entries that actually light something, in order."""
    out = []
    for pixel in effect.get("pixels") or []:
        if isinstance(pixel, dict) and isinstance(pixel.get("count"), int) and pixel["count"] > 0:
            out.append((pixel["count"], pixel.get("color"), bool(pixel.get("disable"))))
    return tuple(out)


def signature(effect):
    """Identify an effect by what it displays, ignoring id, name and brightness."""
    return (
        effect_category(effect),
        effect.get("mode"),
        effect.get("speed"),
        lit_entries(effect) or None,
        effect.get("pixelLen"),
        effect.get("reverse"),
    )


def sig_hash(effect):
    if not isinstance(effect, dict):
        return None
    return hashlib.sha256(repr(signature(effect)).encode()).hexdigest()[:8]


def match_current(current, effects):
    """Work out which saved effect ``currentEffect`` is.

    Controllers have been seen to report no id there, so content is checked
    too. Returns the id-based and the content-based answer; ``id`` is the one
    to believe (the id when it names exactly one effect, else a unique content
    match).
    """
    out = {"id": None, "name": None, "how": "none", "cands": [], "cur_id": None}
    if not isinstance(current, dict):
        return out
    out["cur_id"] = current.get("id")
    wanted = signature(current)
    by_content = [e for e in effects if signature(e) == wanted]
    out["cands"] = [e.get("id") for e in by_content]
    by_id = [e for e in effects if current.get("id") is not None and e.get("id") == current["id"]]
    if len(by_id) == 1:
        out.update(id=by_id[0].get("id"), name=by_id[0].get("name"),
                   how="id" if (by_id[0] in by_content or not by_content) else "id-only")
    elif len(by_content) == 1:
        out.update(id=by_content[0].get("id"), name=by_content[0].get("name"), how="content")
    elif len(by_content) > 1:
        out["how"] = "ambiguous"
    return out


def solid_pixels(color):
    """The pixel array the integration writes for its "HA Color" effect."""
    return [
        {"index": i, "count": 1 if i == 0 else 0, "color": color if i == 0 else 0,
         "disable": False}
        for i in range(MAX_PIXEL_ENTRIES)
    ]


def save_payload(effect, brightness):
    """The payload the integration sends to re-save an effect with a brightness."""
    payload = {key: effect[key] for key in SAVE_KEYS if key in effect}
    category = effect_category(effect)
    if category is not None:
        payload["category"] = category
    payload["brightness"] = brightness
    return payload


def preview_payload(effect, brightness):
    payload = {key: effect[key] for key in ("mode", "speed", "pixelLen", "reverse", "pixels")
               if key in effect}
    category = effect_category(effect)
    if category is not None:
        payload["category"] = category
    payload["brightness"] = brightness
    return payload


def describe_effect(effect):
    """A row of attributes for the report's effect table."""
    pixels = effect.get("pixels") if isinstance(effect.get("pixels"), list) else []
    return {
        "id": effect.get("id"),
        "name": effect.get("name"),
        "category": effect.get("category"),
        "shape": "custom" if pixels else ("built-in" if effect.get("pixelLen") is not None else "?"),
        "mode": effect.get("mode"),
        "speed": effect.get("speed"),
        "brightness": effect.get("brightness"),
        "entries": len(pixels),
        "lit_entries": len(lit_entries(effect)),
        "keys": sorted(k for k in effect if not k.startswith("_")),
    }


# --------------------------------------------------------------------------- #
# Recipes: the command sequences under test                                    #
# --------------------------------------------------------------------------- #
# A step is ("on",), ("view", "S"|"N"), ("save", "change"|"keep"),
# ("preview",), ("poll",) or ("wait", seconds). S is the effect the controller was last showing,
# N a different saved effect. ``family`` groups recipes whose reported state
# stands or falls together when someone watching the lights contradicts it.


class Recipe:
    def __init__(self, steps, start, expect, shows, family, text):
        self.steps = steps
        self.start = start  # "off" or "on": the state the trial starts from
        self.expect = expect  # "on", "off" or "any"
        self.shows = shows  # "S", "N" or None: the effect it should end up showing
        self.family = family
        self.text = text


RECIPES = {
    # --- from off ---------------------------------------------------------
    "control_none": Recipe([], "off", "off", None, "ctl",
                           "send nothing (control: it must stay off)"),
    "on_only": Recipe([("on",)], "off", "on", "S", "same",
                      "power on, nothing else"),
    "on_view_same": Recipe([("on",), ("view", "S")], "off", "on", "S", "same",
                           "power on, select the effect it was last showing"
                           " (Home Assistant 1.4.0's plain turn-on)"),
    "on_view_other": Recipe([("on",), ("view", "N")], "off", "on", "N", "change",
                            "power on, select a different effect"),
    "on_view_view": Recipe([("on",), ("view", "S"), ("view", "S")], "off", "on", "S", "same",
                           "power on, select the last effect twice"),
    "on_save_view": Recipe([("on",), ("save", "change"), ("view", "S")], "off", "on", "S", "same",
                           "power on, re-save the last effect with a new brightness, select it"
                           " (Home Assistant's turn-on with effect + brightness)"),
    "on_resave_view": Recipe([("on",), ("save", "keep"), ("view", "S")], "off", "on", "S", "same",
                             "power on, re-save the last effect unchanged, select it"
                             " (the same automation on its second night)"),
    "on_bounce": Recipe([("on",), ("view", "N"), ("view", "S")], "off", "on", "S", "change",
                        "power on, select a different effect, then the wanted one"),
    "on_save_bounce": Recipe([("on",), ("save", "change"), ("view", "N"), ("view", "S")],
                             "off", "on", "S", "change",
                             "power on, re-save with a new brightness, select a different"
                             " effect, then the wanted one"),
    "auto_bounce": Recipe([("on",), ("view", "N"), ("wait", 5.0), ("on",), ("view", "S")],
                          "off", "on", "S", "change",
                          "what two automation steps send: turn on with a different effect,"
                          " wait 5 s, turn on with the wanted effect"),
    "auto_bounce_bright": Recipe([("on",), ("view", "N"), ("wait", 5.0), ("on",),
                                  ("save", "change"), ("view", "S")],
                                 "off", "on", "S", "change",
                                 "the same two automation steps, the second one with a"
                                 " brightness"),
    "on_preview": Recipe([("on",), ("preview",)], "off", "on", "S", "preview",
                         "power on, then preview the effect's pattern (no select)"),
    "on_poll_view": Recipe([("on",), ("poll",), ("view", "S")], "off", "on", "S", "same",
                           "power on, a status poll, then select the last effect"
                           " (a Home Assistant poll landing mid-command)"),
    "view_only": Recipe([("view", "S")], "off", "any", "S", "noon",
                        "select the last effect without powering on"),
    "view_on": Recipe([("view", "S"), ("on",)], "off", "on", "S", "same",
                      "select the last effect, then power on"),
    "save_on": Recipe([("save", "change"), ("on",)], "off", "on", "S", "same",
                      "re-save with a new brightness, then power on"),
    "save_on_view": Recipe([("save", "change"), ("on",), ("view", "S")], "off", "on", "S", "same",
                           "re-save with a new brightness, power on, select it"),
    "preview_only": Recipe([("preview",)], "off", "any", "S", "noon",
                           "preview the effect's pattern without powering on"),
    # --- while on ---------------------------------------------------------
    "w_nothing": Recipe([], "on", "on", "S", "while",
                        "send nothing (control: it must stay on)"),
    "w_view_same": Recipe([("view", "S")], "on", "on", "S", "while",
                          "select the effect it is already showing"),
    "w_view_same_x2": Recipe([("view", "S"), ("view", "S")], "on", "on", "S", "while",
                             "select the effect it is already showing, twice"),
    "w_view_other": Recipe([("view", "N")], "on", "on", "N", "while",
                           "select a different effect"),
    "w_save": Recipe([("save", "change")], "on", "on", "S", "while",
                     "re-save the showing effect with a new brightness (no select)"),
    "w_save_view": Recipe([("save", "change"), ("view", "S")], "on", "on", "S", "while",
                          "re-save the showing effect with a new brightness, select it"
                          " (Home Assistant's brightness change)"),
    "w_preview": Recipe([("preview",)], "on", "on", "S", "while",
                        "preview the showing effect's pattern with a new brightness"),
    "w_on": Recipe([("on",)], "on", "on", "S", "while",
                   "send power on again"),
    "w_poll": Recipe([("poll",)] * 5, "on", "on", "S", "while",
                     "five status polls in a row"),
}

# Recipes that could serve as "turn on showing the last effect", simplest
# first. The first one that never fails is what the integration should send.
TURN_ON_CANDIDATES = (
    ("on_only", 0.3), ("on_view_same", 0.3), ("view_on", 0.3), ("on_view_same", 5.0),
    ("on_view_same", 15.0), ("on_view_view", 0.3), ("on_bounce", 0.3), ("on_bounce", 3.0),
    ("on_preview", 0.3),
)
# The same, for a turn-on that also has to apply a brightness.
BRIGHTNESS_CANDIDATES = (
    ("save_on", 0.3), ("on_save_view", 0.3), ("save_on_view", 0.3), ("on_save_view", 5.0),
    ("on_preview", 0.3), ("on_save_bounce", 0.3),
)


def recipe_label(recipe, gap):
    if len(RECIPES[recipe].steps) < 2 or abs(gap - SPACING) < 1e-6:
        return recipe
    return "%s@%gs" % (recipe, gap)


# --------------------------------------------------------------------------- #
# The person at the keyboard                                                   #
# --------------------------------------------------------------------------- #


class NoHuman:
    """Nobody is watching: every question gets its default."""

    interactive = False
    gone = True

    def ask_lit(self, prompt):
        return None

    def confirm(self, prompt, default=False):
        return default

    def pause(self, prompt):
        return None

    def choose(self, prompt, options):
        return None


class TerminalHuman:
    interactive = True

    def __init__(self, answer_timeout=75):
        self.gone = False
        self._misses = 0
        self._timeout = answer_timeout

    def _readline(self, timeout=None):
        """A line from the keyboard, or None when nobody answered in time."""
        try:
            if timeout is not None and os.name != "nt":
                import select

                ready, _, _ = select.select([sys.stdin], [], [], timeout)
                if not ready:
                    return None
            line = sys.stdin.readline()
        except (OSError, ValueError):
            line = ""
        if line == "":  # end of input: the terminal is gone
            self.gone = True
            return None
        return line.strip()

    def ask_lit(self, prompt):
        if self.gone:
            return None
        say("\a  >> %s  [y = lit, n = dark, Enter = can't tell]" % prompt)
        line = self._readline(self._timeout)
        if line is None:
            self._misses += 1
            if self._misses >= 2 and not self.gone:
                self.gone = True
                say("     No answer twice in a row, so I'll stop asking. The run carries on by itself.")
            return None
        self._misses = 0
        first = line.lower()[:1]
        return True if first == "y" else False if first == "n" else None

    def confirm(self, prompt, default=False):
        if self.gone:
            return default
        say("%s [%s] " % (prompt, "Y/n" if default else "y/N"))
        line = self._readline()
        if not line:
            return default
        return line.lower().startswith("y")

    def pause(self, prompt):
        if self.gone:
            return
        say(prompt)
        self._readline()

    def choose(self, prompt, options):
        if self.gone:
            return None
        for number, option in enumerate(options, 1):
            say("  %d. %s" % (number, option))
        say(prompt)
        line = self._readline() or ""
        try:
            index = int(line) - 1
        except ValueError:
            return None
        return index if 0 <= index < len(options) else None


# --------------------------------------------------------------------------- #
# The lab                                                                      #
# --------------------------------------------------------------------------- #

DEPTHS = {
    "quick": dict(rounds=1, while_reps=1, variant_reps=1, survey=0, idle=(5,), soak=8, lite=True),
    "standard": dict(rounds=2, while_reps=2, variant_reps=1, survey=6, idle=(5, 15, 45),
                     soak=20, lite=False),
    "deep": dict(rounds=3, while_reps=2, variant_reps=2, survey=12, idle=(5, 15, 45, 120),
                 soak=45, lite=False),
}


class Lab:
    def __init__(self, cloud, clock, journal, human, opts, state=None):
        self.cloud = cloud
        self.clock = clock
        self.journal = journal
        self.human = human
        self.opts = opts
        self.cfg = DEPTHS[opts["depth"]]
        self.state = state or {
            "version": VERSION, "seed": opts["seed"], "depth": opts["depth"],
            "restore": {}, "roles": {}, "calib": {}, "notes": [], "anomalies": [],
        }
        self.effects = []
        self.detail = {}
        self.device = {}
        self.roles = {}  # role -> {"id", "name", "kind"}
        self.trials = []
        self.done = set()
        self.bright = {}  # effect id -> the brightness last saved for it
        self.can_identify = False
        self.lag = 3.0
        self.started = clock.now()
        self.budget = 0.0
        self.spent = 0.0
        self.count = 0
        self._effects_hash = None
        self._current_hash = None
        self._t_ref = 0.0
        self._expected_on = None
        self._after = None
        self.unparseable = 0
        self.attended = bool(opts.get("attended"))

    # ----- state ---------------------------------------------------------- #

    def save_state(self):
        self.state["roles"] = self.roles
        self.journal.save_json("state.json", self.state)

    def note(self, text):
        self.state["notes"].append(text)
        self.journal.event("note", text=text)

    def anomaly(self, kind, **data):
        data["kind"] = kind
        data["at"] = self.journal.stamp()
        self.state["anomalies"].append(data)
        self.journal.event("anomaly", **data)

    # ----- device --------------------------------------------------------- #

    def pick_device(self):
        reply = self.cloud.devices()
        if not reply.ok:
            raise Abort("Could not list your Trimlight controllers: %s" % reply.problem())
        data = reply.payload.get("data") if isinstance(reply.payload, dict) else None
        devices = [d for d in data or [] if isinstance(d, dict) and d.get("deviceId")]
        if not devices:
            raise Abort("The Trimlight account has no controllers.")
        wanted = self.opts.get("device") or self.state.get("device_hash")
        chosen = None
        if wanted:
            low = str(wanted).lower()
            for dev in devices:
                digest = hashlib.sha256(str(dev["deviceId"]).encode()).hexdigest()[:12]
                if low in (str(dev.get("name", "")).lower(), digest) or (
                    len(low) >= 4 and str(dev["deviceId"]).lower().endswith(low)
                ):
                    chosen = dev
            if chosen is None:
                raise Abort("No controller matches '%s'." % wanted)
        elif len(devices) == 1:
            chosen = devices[0]
        else:
            names = ["%s (%s)" % (d.get("name") or "unnamed", mask_id(d["deviceId"]))
                     for d in devices]
            index = self.human.choose("Which controller? Type its number and press Enter:", names)
            if index is None:
                raise Abort("There are %d controllers on this account; say which with"
                            " --device NAME." % len(devices))
            chosen = devices[index]
        self.cloud.device_id = chosen["deviceId"]
        self.device = {
            "name": chosen.get("name"),
            "id": mask_id(chosen["deviceId"]),
            "fw": chosen.get("fwVersionName"),
            "connectivity": chosen.get("connectivity"),
        }
        self.state["device_hash"] = hashlib.sha256(
            str(chosen["deviceId"]).encode()).hexdigest()[:12]
        self.state["device"] = self.device
        if chosen.get("connectivity") != 1:
            raise Abort("The controller '%s' is offline according to Trimlight's cloud."
                        " Get it back online (check it in the Trimlight app) and start"
                        " again." % chosen.get("name"))

    def wait_cloud(self, why):
        """Wait out a cloud or controller outage, for up to 45 minutes."""
        say("  ! %s. Waiting for the cloud and the controller to come back…" % why)
        self.anomaly("outage", why=why)
        started = self.clock.now()
        while self.clock.now() - started < 45 * 60:
            self.clock.sleep(30)
            reply = self.cloud.devices()
            data = reply.payload.get("data") if reply.ok and isinstance(reply.payload, dict) else []
            for dev in data or []:
                if isinstance(dev, dict) and dev.get("deviceId") == self.cloud.device_id:
                    if dev.get("connectivity") == 1 and self.read()["ok"]:
                        say("  ! Back after %s." % fmt_dur(self.clock.now() - started))
                        return
        raise Abort("The cloud or the controller stayed unreachable for 45 minutes (%s)." % why)

    # ----- reading -------------------------------------------------------- #

    def read(self, notify=True, settle=1.0):
        """Ask the controller to report, then fetch what the cloud holds."""
        rd = {"ok": False, "on": None, "switch": None, "eff_id": None, "eff_name": None,
              "how": "none", "cands": [], "cur_id": None, "bright": None, "sig": None}
        if notify:
            self.cloud.notify()
            self.clock.sleep(settle)
        reply = self.cloud.get()
        rd["mono"] = self.clock.now()
        if reply.ok and isinstance(reply.payload, dict):
            detail = reply.payload
            self.detail = detail
            if isinstance(detail.get("effects"), list):
                self._take_effects(detail["effects"])
            current = detail.get("currentEffect")
            current = current if isinstance(current, dict) else None
            match = match_current(current, self.effects)
            switch = detail.get("switchState")
            rd.update(ok=True, switch=switch, on=None if switch is None else switch != 0,
                      eff_id=match["id"], eff_name=match["name"], how=match["how"],
                      cands=match["cands"], cur_id=match["cur_id"],
                      bright=(current or {}).get("brightness"), sig=sig_hash(current))
            digest = jdump(current)
            if digest != self._current_hash:
                self._current_hash = digest
                self.journal.event("current", cur=current, switch=switch)
        else:
            rd["err"] = reply.problem()
            if reply.code == UNPARSEABLE_CODE:
                self.unparseable += 1
        return rd

    def poll_like_ha(self):
        """One poll exactly as the integration makes it: list, notify, detail."""
        self.cloud.devices()
        return self.read(settle=0.0)

    def _take_effects(self, effects):
        self.effects = [e for e in effects if isinstance(e, dict)]
        digest = jdump(self.effects)
        if digest != self._effects_hash:
            self._effects_hash = digest
            self.journal.event("effects", effects=self.effects)

    def wait_until(self, test, timeout, every=4.0, first_wait=0.0):
        """Poll until ``test(reading)`` holds. Returns that reading, or None."""
        started = self.clock.now()
        if first_wait:
            self.clock.sleep(first_wait)
        while True:
            rd = self.read()
            if rd["ok"] and test(rd):
                return rd
            if self.clock.now() - started >= timeout:
                return None
            self.clock.sleep(every)

    def shows(self, rd, effect):
        """Is the controller reporting this effect? True, False, or None (can't tell)."""
        if effect is None or not rd.get("ok", True):
            return None
        how = rd.get("how")
        if how in ("id", "id-only", "content"):
            return rd.get("eff_id") == effect.get("id")
        if how == "ambiguous":
            return None if effect.get("id") in (rd.get("cands") or []) else False
        if self.can_identify and rd.get("sig") is not None:
            return False  # it reports a pattern, and it is none of the saved effects
        return None

    # ----- effects under test --------------------------------------------- #

    def eff(self, role):
        """The saved effect playing ``role``, as the controller lists it now."""
        info = self.roles.get(role)
        if not info:
            return None
        for effect in self.effects:
            if effect.get("id") == info["id"]:
                return effect
        named = [e for e in self.effects if e.get("name") == info["name"]]
        if len(named) == 1 and named[0].get("id") is not None:
            info["id"] = named[0]["id"]  # the cloud gave it a new id
            return named[0]
        return None

    def other(self, role):
        """A different effect to select: preferably one of the user's own."""
        mine = self.eff(role)
        for candidate in ("A", "A2", "F", "T", "C", "H"):
            effect = self.eff(candidate)
            if candidate != role and effect is not None and mine is not None \
                    and effect.get("id") != mine.get("id"):
                return effect
        return None

    def _role(self, role, effect, kind):
        self.roles[role] = {"id": effect["id"], "name": effect.get("name"), "kind": kind}

    def choose_specimens(self, first):
        usable = [e for e in self.effects if e.get("id") is not None and e.get("name")]
        own = [e for e in usable if e["name"] not in LAB_NAMES]
        ha = next((e for e in own if e["name"] == HA_COLOR_NAME), None)
        plain = [e for e in own if e is not ha]
        focus = None
        for name in self.opts.get("focus") or FOCUS_NAMES:
            focus = focus or next(
                (e for e in plain if e["name"].strip().lower() == name.strip().lower()), None)
        current = next((e for e in own if e["id"] == first.get("eff_id")), None)
        self.state["original"] = {
            "switch": first.get("switch"),
            "effect_id": current["id"] if current else None,
            "effect_name": current["name"] if current else None,
        }
        if focus is None:
            focus = current if current in plain else (plain[0] if plain else None)
        rest = [e for e in plain if e is not focus]
        if focus is not None:
            self._role("F", focus, "existing")
        if ha is not None:
            self._role("H", ha, "ha")
        for role, effect in zip(("A", "A2"), rest):
            self._role(role, effect, "existing")
        for number, effect in enumerate(rest[2:2 + self.cfg["survey"]], 1):
            self._role("E%d" % number, effect, "existing")
        if current is not None:
            self._role("CUR", current, "ha" if current is ha else "existing")

    def create_lab_effects(self):
        """Create the lab's own effects, adopting any an earlier run left behind."""
        created = self.state["calib"].setdefault("created", {})
        for role, name in (("T", LAB_COPY), ("C", LAB_COLOR), ("X", LAB_CAT2)):
            existing = next((e for e in self.effects if e.get("name") == name), None)
            if existing is not None and existing.get("id") is not None:
                self._role(role, existing, "lab")
        source = self.eff("A") or self.eff("F")
        if "T" not in self.roles and source is not None:
            twin = {key: copy.deepcopy(source[key])
                    for key in ("mode", "speed", "pixelLen", "reverse", "pixels") if key in source}
            if isinstance(twin.get("speed"), int):
                # One step of speed apart, so the twin can be told from the
                # original by content when the controller reports no id.
                twin["speed"] += -1 if twin["speed"] > 0 else 1
            twin.update(id=-1, name=LAB_COPY, category=effect_category(source),
                        brightness=source.get("brightness", 200))
            created[LAB_COPY] = self._create("T", twin)
            self.state["twin_of"] = source.get("name")
        ha = self.eff("H")
        taken = {entry[1] for entry in lit_entries(ha)} if ha else set()
        colors = [c for c in (0x00FF00, 0x0000FF, 0xFF00FF, 0x00FFFF) if c not in taken]
        solid = {"id": -1, "category": 1, "mode": 0, "speed": 127, "brightness": 200}
        if "C" not in self.roles:
            created[LAB_COLOR] = self._create(
                "C", dict(solid, name=LAB_COLOR, pixels=solid_pixels(colors[0])))
        if "X" not in self.roles and LAB_CAT2 not in created:
            # The cloud is documented to reject category 2. Whether it does is
            # one call to find out, and if it takes it, that is a test subject.
            created[LAB_CAT2] = self._create(
                "X", dict(solid, name=LAB_CAT2, category=2, pixels=solid_pixels(colors[1])))
        if "F" not in self.roles:
            for role in ("H", "C", "T"):
                if self.has(role):
                    self.roles["F"] = dict(self.roles[role])
                    break
        self.save_state()

    def _create(self, role, payload):
        if self.state.get("no_creates") or len(self.effects) >= MAX_EFFECTS:
            return "skipped"
        name = payload["name"]
        for attempt in (1, 2):
            reply = self.cloud.save(payload)
            if reply.code not in (0, None):
                return reply.problem()  # the cloud refused: nothing was created
            self.clock.sleep(1.5)
            rd = self.read()
            # A create is never re-sent blind (it could leave a duplicate), but
            # once the list shows it did not arrive, one more try is safe.
            if reply.ok or not rd["ok"] or attempt == 2 or any(
                    e.get("name") == name for e in self.effects):
                break
            self.clock.sleep(3.0)
        new_id = reply.payload.get("id") if reply.ok and isinstance(reply.payload, dict) else None
        if not rd["ok"]:
            # The controller's data may no longer parse because of this effect.
            if new_id is not None:
                self.cloud.delete(new_id)
                self.clock.sleep(1.5)
                self.read()
            self.state["no_creates"] = True
            return "removed again: the controller's data stopped loading (%s)" % rd.get("err")
        found = [e for e in self.effects if e.get("name") == name and e.get("id") is not None]
        if not found:
            return reply.problem() or "saved, but it never appeared in the effect list"
        effect = next((e for e in found if e["id"] == new_id), found[0])
        self._role(role, effect, "lab")
        self.save_state()
        return "created"

    def _next_brightness(self, effect, change):
        stored = self.bright.get(effect["id"])
        if stored is None:
            stored = effect.get("brightness") if isinstance(effect.get("brightness"), int) else 200
        if not change:
            return stored
        return BRIGHT_B if stored == BRIGHT_A else BRIGHT_A

    def _remember_original(self, effect):
        key = str(effect["id"])
        if effect.get("name") in LAB_NAMES or key in self.state["restore"]:
            return
        self.state["restore"][key] = {"name": effect.get("name"),
                                      "brightness": effect.get("brightness")}
        self.save_state()

    # ----- getting to a known starting point ------------------------------ #

    def _check_expected(self, rd):
        """Notice the controller changing state when nothing was sent to it."""
        if self._expected_on is None or rd.get("on") is None:
            return
        if rd["on"] != self._expected_on:
            self.anomaly("changed_between_trials", after=self._after,
                         was="on" if self._expected_on else "off",
                         now="on" if rd["on"] else "off")

    def _helper(self, exclude):
        """A saved effect that is none of ``exclude``, the user's own first."""
        roles = ["A", "A2", "F", "T", "C", "H", *sorted(r for r in self.roles if r[0] == "E")]
        for role in roles:
            effect = self.eff(role)
            if effect is not None and effect.get("id") not in exclude:
                return effect
        return None

    def select_as_change(self, effect, current_id, pause):
        """Select ``effect`` so that every select sent is a change of effect.

        Selecting a different effect is the one route the user has seen work,
        and re-selecting the effect a controller already holds is one of the
        things under suspicion, so housekeeping never does it: it goes through
        an effect that is neither the wanted one nor the current one.
        """
        replies = []
        helper = self._helper({effect.get("id"), current_id})
        if helper is not None:
            replies.append(self.cloud.view(helper["id"]))
            self.clock.sleep(pause)
        replies.append(self.cloud.view(effect["id"]))
        return replies

    def ensure_showing(self, effect, setup):
        """Get the controller on and showing ``effect``, by changes of effect
        only, whatever state the previous trial left it in."""
        problems = []
        for attempt in (1, 2):
            rd = self.read()
            if not rd["ok"]:
                self.wait_cloud("could not read the controller (%s)" % rd.get("err"))
                rd = self.read()
            if attempt == 1:
                self._check_expected(rd)
            # After a failed first attempt the controller was last told to
            # show the wanted effect, whatever it reports.
            current_id = rd.get("eff_id") if rd.get("eff_id") is not None else (
                effect["id"] if attempt == 2 else None)
            pause = 3.0 if attempt == 1 else 9.0
            replies = []
            if attempt == 2:
                replies.append(self.cloud.switch(SWITCH_OFF))
                self.clock.sleep(pause)
                rd = {"on": False}
            if not rd.get("on"):
                replies.append(self.cloud.switch(SWITCH_MANUAL))
                self.clock.sleep(pause)
            replies += self.select_as_change(effect, current_id, pause)
            problems += [r.problem() for r in replies if not r.ok]
            self.clock.sleep(max(2.0, min(self.lag, 10.0)))
            got = self.wait_until(
                lambda r: r["on"] and self.shows(r, effect) is not False, timeout=40)
            if got is not None:
                setup.update(attempts=attempt, problems=problems,
                             effect_seen=self.shows(got, effect))
                return True
        setup.update(attempts=2, problems=problems, effect_seen=False)
        return False

    def go_off(self, spec, setup):
        """Switch off and stay off for the trial's dwell time."""
        reply = self.cloud.switch(SWITCH_OFF)
        t_off = self.clock.now()
        dwell = spec["dwell"]
        verified = None
        if not reply.ok:
            setup.setdefault("problems", []).append(reply.problem())
        if spec["poll"]:
            # A long wait, polled every 30 s as Home Assistant would.
            rd = None
            while t_off + dwell - self.clock.now() > 40:
                self.clock.sleep(30.0)
                rd = self.poll_like_ha()
            verified = bool(rd and rd["ok"] and rd["on"] is False) if rd else None
        elif not spec["quiet"] and not spec.get("silent"):
            self.clock.sleep(max(0.0, dwell - 9.0 - (self.clock.now() - t_off)))
            verified = self.wait_until(lambda r: r["on"] is False, timeout=30, every=5) is not None
        left = t_off + dwell - self.clock.now()
        if left > 0:
            self.clock.sleep(left)
        setup["off_verified"] = verified
        return verified is not False

    # ----- one trial ------------------------------------------------------ #

    def run_trial(self, spec):
        if spec["key"] in self.done:
            return None
        rec = RECIPES[spec["recipe"]]
        effect = self.eff(spec["role"])
        other = self.other(spec["role"])
        needs_other = any(step[0] == "view" and step[1] == "N" for step in rec.steps)
        if effect is None or (needs_other and other is None):
            self.journal.event("skip", key=spec["key"], why="effect not available")
            self.done.add(spec["key"])
            return None
        tr = {
            "key": spec["key"], "stage": spec["stage"], "recipe": spec["recipe"],
            "gap": spec["gap"], "role": spec["role"], "effect": effect.get("name"),
            "effect_id": effect.get("id"), "other": other.get("name") if other else None,
            "dwell": spec["dwell"], "quiet": spec["quiet"], "poll": spec["poll"],
            "silent": bool(spec.get("silent")), "cold": bool(spec.get("cold")),
            "attended": bool(spec.get("attended")) and not self.human.gone,
            "start": rec.start, "at": self.journal.stamp(),
            "setup": {}, "steps": [], "samples": [], "human": {},
        }
        self.journal.event("trial", key=spec["key"])
        try:
            if tr["cold"]:
                tr["setup"] = {"ok": True, "route": "cold"}
            else:
                ok = self.ensure_showing(effect, tr["setup"])
                if rec.start == "off":
                    ok = self.go_off(spec, tr["setup"]) and ok
                else:
                    self.clock.sleep(DWELL_ON)
                    if not spec["quiet"]:
                        rd = self.read()
                        ok = ok and bool(rd["ok"] and rd["on"]
                                         and self.shows(rd, effect) is not False)
                tr["setup"]["ok"] = bool(ok)
            self._exec(tr, spec, rec, effect, other)
            self._observe(tr, spec)
        except (Abort, KeyboardInterrupt):
            raise
        except Exception as err:  # one broken trial must not end a long run
            tr["crash"] = "%s: %s" % (type(err).__name__, err)
            self.journal.event("crash", key=spec["key"], error=tr["crash"])
        self._judge(tr, rec, effect, other)
        self.journal.trial(tr)
        self.trials.append(tr)
        self.done.add(spec["key"])
        self.count += 1
        self.spent += spec["est"]
        self._expected_on = tr["out"].get("on_final")
        self._after = tr["key"]
        self._print(tr)
        if tr["out"]["cat"] in ("no_data", "api_error"):
            rd = self.read()
            if not rd["ok"]:
                self.wait_cloud("the controller stopped answering (%s)" % rd.get("err"))
        return tr

    def _exec(self, tr, spec, rec, effect, other):
        """Send the recipe's commands, timed like the integration sends them."""
        t0 = None
        for index, step in enumerate(rec.steps):
            gap = READ_SPACING if index == 0 else spec["gap"]
            op = step[0]
            info = {"op": op}
            if op == "wait":
                self.clock.sleep(step[1])
                tr["steps"].append({"op": "wait", "s": step[1]})
                continue
            if op == "on":
                reply = self.cloud.switch(SWITCH_MANUAL, gap=gap)
            elif op == "view":
                target = effect if step[1] == "S" else other
                info["effect"] = target.get("name")
                reply = self.cloud.view(target["id"], gap=gap)
            elif op == "save":
                value = self._next_brightness(effect, change=step[1] == "change")
                info["brightness"] = value
                self._remember_original(effect)
                reply = self.cloud.save(save_payload(effect, value), gap=gap)
                if reply.ok:
                    tr["bright_want"] = value
                    new_id = reply.payload.get("id") if isinstance(reply.payload, dict) else None
                    if new_id not in (None, -1, effect["id"]):
                        # The cloud moved the effect to a new id; follow it.
                        info["new_id"] = new_id
                        self.roles[spec["role"]]["id"] = new_id
                        effect = dict(effect, id=new_id)
                    self.bright[effect["id"]] = value
            elif op == "preview":
                value = self._next_brightness(effect, change=True)
                info["brightness"] = value
                tr["bright_want"] = value
                reply = self.cloud.preview(preview_payload(effect, value), gap=gap)
            else:  # "poll"
                self.cloud.notify(gap=gap)
                reply = self.cloud.get(gap=SPACING)
            if t0 is None:
                t0 = reply.sent_at
            info.update(t=round(reply.sent_at - t0, 2), ms=reply.ms, ok=reply.ok,
                        code=reply.code, tries=reply.attempts)
            if not reply.ok:
                info["err"] = reply.problem()
            tr["steps"].append(info)
            if not reply.ok:
                tr["api_error"] = "%s: %s" % (op, reply.problem())
                break
        self._t_ref = self.clock.now()

    def _observe(self, tr, spec):
        """Read the controller back at set moments after the last command."""
        offsets = spec["obs"]
        ask = {}
        if tr["attended"]:
            early = next((o for o in offsets if o >= 15), offsets[-1])
            ask = {early: "early", offsets[-1]: "late"}
        for offset in offsets:
            wait = self._t_ref + offset - self.clock.now()
            if wait > 0:
                self.clock.sleep(wait)
            rd = self.poll_like_ha() if spec.get("poll_obs") else self.read()
            tr["samples"].append({
                "t": round(rd["mono"] - self._t_ref, 1), "ok": rd["ok"], "on": rd["on"],
                "sw": rd["switch"], "eff": rd["eff_name"], "eff_id": rd["eff_id"],
                "how": rd["how"], "cands": rd["cands"], "cur_id": rd["cur_id"],
                "bright": rd["bright"], "sig": rd["sig"],
            })
            if offset in ask and not self.human.gone:
                answer = self.human.ask_lit("Look at the lights NOW. Are they lit?")
                tr["human"][ask[offset]] = answer
                self.journal.event("human", key=tr["key"], when=ask[offset], lit=answer)

    def _judge(self, tr, rec, effect, other):
        """Boil a trial's samples down to what happened."""
        good = [s for s in tr["samples"] if s["ok"] and s["on"] is not None]
        out = {"cat": "ok"}
        if tr.get("crash") or not good:
            out["cat"] = "no_data"
        elif tr.get("api_error"):
            out["cat"] = "api_error"
        if good:
            final = good[-1]
            ons = [s["t"] for s in good if s["on"]]
            out["on_final"] = bool(final["on"])
            out["pattern"] = "".join("1" if s["on"] else "0" for s in good)
            out["ever_on"] = bool(ons)
            out["first_on"] = ons[0] if ons else None
            out["last_on"] = ons[-1] if ons else None
            out["off_from"] = next(
                (s["t"] for s in good if not s["on"] and ons and s["t"] > ons[0]), None)
            out["stable"] = len(good) < 2 or good[-1]["on"] == good[-2]["on"]
            out["effect"] = final["eff"]
            want = effect if rec.shows == "S" else other if rec.shows == "N" else None
            out["effect_ok"] = self.shows(final, want) if final["on"] else None
            out["bright"] = final["bright"]
            if "bright_want" in tr and isinstance(final["bright"], int) and final["on"]:
                out["bright_ok"] = final["bright"] == tr["bright_want"]
        out["human_early"] = tr["human"].get("early")
        out["human_late"] = tr["human"].get("late")
        tr["out"] = out

    def _print(self, tr):
        out = tr["out"]
        if out["cat"] == "no_data":
            result = "NO DATA  (%s)" % (tr.get("crash") or "the controller could not be read")
        else:
            if RECIPES[tr["recipe"]].start == "on":
                state = "stayed ON" if out["on_final"] else "went OFF"
            else:
                state = "ON " if out["on_final"] else "OFF"
            detail = []
            if not out["on_final"] and out["ever_on"]:
                detail.append("reported on until +%ds" % out["last_on"])
            elif not out["on_final"] and RECIPES[tr["recipe"]].start == "off":
                detail.append("never reported on")
            if out["on_final"] and out.get("effect_ok") is False:
                detail.append("but showing %s" % (out["effect"] or "something else"))
            if out.get("bright_ok") is False:
                detail.append("brightness not applied")
            if out["human_late"] is not None:
                detail.append("you saw: %s" % ("lit" if out["human_late"] else "dark"))
            if tr.get("api_error"):
                detail.append("API %s" % tr["api_error"])
            if not tr["setup"].get("ok", True):
                detail.append("start state unconfirmed")
            result = state + ("  (%s)" % ", ".join(detail) if detail else "")
        left = max(0.0, self.budget - self.spent)
        stage = tr["stage"]
        if stage == "idle":
            stage = "idle %dm" % (tr["dwell"] // 60)
        say("  %3d  %-9s %-20s %-14.14s -> %s" % (
            self.count, stage, recipe_label(tr["recipe"], tr["gap"]),
            tr["effect"] or "?", result))
        if self.count % 10 == 0:
            say("       … %s elapsed, about %s to go" % (
                fmt_dur(self.clock.now() - self.started), fmt_dur(left)))

    # ----- first contact -------------------------------------------------- #

    def preflight(self, resumed=False):
        """Look without touching: is the controller readable, and left alone?"""
        say("Checking the controller (about a minute, nothing is switched yet)…")
        reads = []
        for index in range(3):
            if index:
                self.clock.sleep(18)
            reads.append(self.read())
        good = [r for r in reads if r["ok"]]
        if len(good) < 2:
            raise Abort("Trimlight's cloud would not report the controller's state (%s)."
                        " Try again in a few minutes." % reads[-1].get("err"))
        if not self.effects:
            raise Abort("The controller reports no saved effects, so there is nothing to select.")
        still = len({(r["switch"], r["sig"]) for r in good}) == 1
        self.state["calib"].setdefault("still", still)
        if not still:
            self.anomaly("changed_during_preflight",
                         seen=[(r["switch"], r["eff_name"]) for r in good])
            say("  ! The controller changed state while nothing was being sent. Something"
                " else is controlling it (Home Assistant still enabled? the Trimlight app?).")
        first = good[-1]
        if resumed and self.state.get("roles"):
            self.roles = self.state["roles"]
        else:
            self.choose_specimens(first)
            self.state["started"] = self.journal.stamp()
            self.journal.save_json("snapshot_before.json", scrub(self.detail))
        if not self.has("F") and not self.has("H"):
            raise Abort("The controller has no saved effect this script can select.")
        self.save_state()
        return first

    # ----- the plan ------------------------------------------------------- #

    # Roles the plan may count on before their effects exist (lab effects
    # are only created once the cold-start test is over).
    _assume = frozenset()

    def has(self, role):
        return role in self._assume or self.eff(role) is not None

    @property
    def q_role(self):
        """The second effect given the full treatment: "HA Color", or its lab twin."""
        return "H" if self.has("H") else "C" if self.has("C") else None

    def spec(self, stage, recipe, role, gap=SPACING, dwell=DWELL_OFF, quiet=False,
             poll=False, tag="", **extra):
        rec = RECIPES[recipe]
        obs = extra.pop("obs", None)
        if obs is None:
            obs = OBS_QUIET if quiet else OBS_FROM_OFF if rec.start == "off" else OBS_WHILE_ON
        key = "|".join((stage, recipe_label(recipe, gap), role, tag, "d%d" % dwell,
                        ("q" if quiet else "") + ("p" if poll else "")))
        spec = dict(stage=stage, recipe=recipe, role=role, gap=gap, dwell=dwell, quiet=quiet,
                    poll=poll, obs=tuple(obs), key=key)
        spec.update(extra)
        seconds = 0.0 if spec.get("cold") else 26.0
        if rec.start == "off":
            seconds += 0.0 if spec.get("cold") else dwell
        else:
            seconds += DWELL_ON + 3
        seconds += len(rec.steps) * (gap + 0.6) + spec["obs"][-1] + 3
        if spec.get("attended"):
            seconds += 15
        spec["est"] = seconds
        return spec

    def _shuffled(self, stage, specs):
        seed = zlib.crc32(("%s:%s" % (self.state["seed"], stage)).encode())
        random.Random(seed).shuffle(specs)  # noqa: S311 - trial order, not a secret
        return specs

    def plan_watched(self):
        rows = [("on_view_other", "F"), ("w_view_same", "F"), ("on_view_same", "F"),
                ("on_only", "F"), ("on_save_view", "F"), ("on_bounce", "F"),
                ("auto_bounce_bright", "F"), ("view_only", "F")]
        q = self.q_role
        if q:
            rows += [("on_view_same", q), ("on_only", q), ("on_view_other", q)]
        return [self.spec("watched", recipe, role, attended=True) for recipe, role in rows]

    def plan_while(self, rep):
        stage = "while%d" % rep
        lite = self.cfg["lite"]
        q = self.q_role
        rows = [(r, "F") for r in ("w_nothing", "w_view_same", "w_view_other", "w_save",
                                   "w_save_view", "w_preview", "w_on")]
        if q:
            rows += [(r, q) for r in ("w_view_same", "w_save_view")]
        if not lite:
            rows += [("w_view_same_x2", "F"), ("w_poll", "F")]
            if q:
                rows += [(r, q) for r in ("w_view_other", "w_save", "w_preview")]
            if self.has("T"):
                rows += [(r, "T") for r in ("w_view_same", "w_view_other", "w_save_view")]
            if self.has("A"):
                rows += [(r, "A") for r in ("w_view_same", "w_view_other")]
        return self._shuffled(stage, [
            self.spec(stage, recipe, role, gap=5.0 if recipe == "w_poll" else SPACING)
            for recipe, role in rows])

    def plan_core(self, rnd):
        stage = "core%d" % rnd
        full = (("on_only", SPACING), ("on_view_same", SPACING), ("on_view_same", 5.0),
                ("on_view_other", SPACING), ("on_view_view", SPACING),
                ("on_save_view", SPACING), ("on_bounce", SPACING), ("on_preview", SPACING),
                ("auto_bounce", SPACING), ("auto_bounce_bright", SPACING))
        sub = (("on_only", SPACING), ("on_view_same", SPACING), ("on_view_other", SPACING),
               ("on_bounce", SPACING))
        q = self.q_role
        rows = [(r, g, "F") for r, g in full]
        if q:
            rows += [(r, g, q) for r, g in full]
        # The user's own effect "A" is only ever selected, never saved, so it
        # stays exactly as the Trimlight app wrote it.
        if self.has("A"):
            rows += [(r, g, "A") for r, g in sub]
        for role in ("T",) if self.cfg["lite"] else ("T", "C", "X"):
            if self.has(role) and role != q:
                rows += [(r, g, role) for r, g in sub] + [("on_save_view", SPACING, role)]
        return self._shuffled(stage, [self.spec(stage, r, role, gap=g) for r, g, role in rows])

    def plan_survey(self):
        rows = []
        for number in range(1, self.cfg["survey"] + 1):
            role = "E%d" % number
            if self.has(role):
                rows += [self.spec("survey", "on_view_same", role),
                         self.spec("survey", "on_only", role)]
        return self._shuffled("survey", rows)

    def plan_variants(self, rep):
        stage = "var%d" % rep

        def one(recipe, role="F", **kw):
            return self.spec(stage, recipe, role, **kw)

        rows = [one("control_none"), one("view_on"), one("save_on"), one("on_save_bounce"),
                one("on_view_same", gap=15.0), one("on_bounce", gap=3.0),
                one("on_view_same", quiet=True), one("on_view_other", quiet=True)]
        if not self.cfg["lite"]:
            rows += [one("view_only"), one("preview_only"), one("save_on_view"),
                     one("on_resave_view"), one("on_poll_view"), one("on_save_view", gap=5.0),
                     one("on_save_view", quiet=True),
                     one("on_view_same", dwell=120.0, poll=True, tag="2min")]
            q = self.q_role
            if q:
                rows += [one("on_resave_view", q), one("on_save_bounce", q), one("save_on", q),
                         one("save_on_view", q), one("on_save_view", q, gap=5.0),
                         one("on_view_same", q, gap=15.0), one("on_bounce", q, gap=3.0)]
        return self._shuffled(stage, rows)

    def plan_idle(self):
        """Long waits before turning on, using whatever has worked so far."""
        result = analyse(self.trials, self.meta())
        best = result["best"]["plain"] or ("on_view_other", SPACING)
        rows = []
        for minutes in self.cfg["idle"]:
            rows.append(self.spec("idle", best[0], "F", gap=best[1], dwell=minutes * 60.0,
                                  poll=True, tag="%dm" % minutes))
            if result["grades"]["ha_plain"]["grade"] == "PASS" and best[0] != "on_view_same":
                rows.append(self.spec("idle", "on_view_same", "F", dwell=minutes * 60.0,
                                      poll=True, tag="%dm" % minutes))
        if not self.cfg["lite"]:
            minutes = self.cfg["idle"][1]
            rows.append(self.spec("idle", best[0], "F", gap=best[1], dwell=minutes * 60.0,
                                  silent=True, tag="%dm-silent" % minutes))
        return rows

    def plan_soak(self):
        result = analyse(self.trials, self.meta())
        best = result["best"]["plain"] or ("on_view_other", SPACING)
        obs = tuple(range(30, self.cfg["soak"] * 60 + 1, 30))
        return [self.spec("soak", best[0], "F", gap=best[1], obs=obs, poll_obs=True)]

    def plan_rewrite(self):
        """Re-save one of the user's untouched effects, then test it again."""
        if not self.opts.get("rewrite_ok") or not self.has("A"):
            return []
        if not self.state.get("rewrote"):
            result = analyse(self.trials, self.meta())
            if not result["rewrite_useful"]:
                self.note("The re-save experiment was skipped: '%s' does not behave differently"
                          " from the effects Home Assistant has saved, so re-saving it would"
                          " show nothing." % self.roles["A"]["name"])
                return []
            effect = self.eff("A")
            say("\n  Re-saving '%s' through the API, unchanged…" % effect.get("name"))
            reply = self.cloud.save(save_payload(effect, effect.get("brightness")))
            if not reply.ok:
                self.note("Re-saving '%s' failed: %s" % (effect.get("name"), reply.problem()))
                return []
            self.state["rewrote"] = effect.get("name")
            self.save_state()
            self.clock.sleep(3)
        rows = []
        for rep in (1, 2):
            rows += [self.spec("rewrite", recipe, "A", tag="after%d" % rep)
                     for recipe in ("on_only", "on_view_same", "on_view_other", "on_bounce")]
        return rows

    def estimate_plan(self):
        """Roughly how long the whole run takes, before any of it has happened."""
        self._assume = frozenset({"T", "C"})
        try:
            specs = self.plan_watched() if self.attended else []
            for rep in range(1, self.cfg["while_reps"] + 1):
                specs += self.plan_while(rep)
            for rnd in range(1, self.cfg["rounds"] + 1):
                specs += self.plan_core(rnd)
            specs += self.plan_survey()
            for rep in range(1, self.cfg["variant_reps"] + 1):
                specs += self.plan_variants(rep)
        finally:
            self._assume = frozenset()
        total = 240.0 + sum(spec["est"] for spec in specs)
        total += sum(minutes * 60 + 150 for minutes in self.cfg["idle"])
        if not self.cfg["lite"]:
            total += self.cfg["idle"][1] * 60 + 150
        total += self.cfg["soak"] * 60 + 60
        if self.opts.get("rewrite_ok") and self.has("A"):
            total += 8 * 150
        self.budget = total
        return total

    # ----- stages --------------------------------------------------------- #

    def run_stage(self, title, specs):
        specs = [s for s in specs if s["key"] not in self.done]
        if not specs:
            return
        say("\n── %s: %d trials, about %s ──" % (
            title, len(specs), fmt_dur(sum(s["est"] for s in specs))))
        self.journal.event("stage", title=title, trials=len(specs))
        for spec in specs:
            self.run_trial(spec)
        self.checkpoint()

    def checkpoint(self, final=False):
        result = analyse(self.trials, self.meta())
        write_report(self.journal.dir, result)
        if not final and result["bullets"]:
            say("\n  So far:")
            for line in result["bullets"][:4]:
                say("    • " + line)
        return result

    def stage_idle(self):
        specs = [s for s in self.plan_idle() if s["key"] not in self.done]
        if not specs:
            return
        say("\n── Turning on after a long time off: %d trials, about %s ──" % (
            len(specs), fmt_dur(sum(s["est"] for s in specs))))
        for spec in specs:
            tr = self.run_trial(spec)
            if tr is not None and tr["out"].get("on_final") is False:
                # Would simply sending it again have rescued it?
                self.run_trial(self.spec("retry", spec["recipe"], spec["role"], gap=spec["gap"],
                                         cold=True, tag=spec["key"].split("|")[3]))
        self.checkpoint()

    def stage_cold(self):
        cal = self.state["calib"]
        if cal.get("cold_done"):
            return
        cal["cold_done"] = True
        if (self.state.get("original") or {}).get("switch") != SWITCH_OFF:
            self.note("The controller was already on when the run started, so the cold-start"
                      " test (the automation's exact commands after hours off) was skipped.")
            return
        role = "CUR" if self.has("CUR") else "F" if self.has("F") else "H"
        say("\n── Cold start: the automation's exact commands, before anything else"
            " touches the controller ──")
        self.run_trial(self.spec("cold", "on_view_same", role, cold=True,
                                 attended=self.attended))
        self.save_state()

    def stage_calibrate(self):
        """Learn how quickly, and how faithfully, the cloud reports the controller."""
        cal = self.state["calib"]
        if "on_lag" in cal:
            self.can_identify = bool(cal.get("identify"))
            self.lag = cal.get("lag", 3.0)
            return
        self._expected_on = None  # calibration switches the controller itself
        say("\n── Learning how the controller reports its state ──")
        rd = self.read()
        held = rd.get("eff_id")
        first = self._helper({held})
        second = self._helper({held, first["id"]} if first else {held}) or self._helper(
            {first["id"]} if first else set())
        if first is None or second is None:
            raise Abort("This needs at least two saved effects on the controller. Create one"
                        " more in the Trimlight app and start again.")
        seen_on = None
        for attempt, pause in ((1, 3.0), (2, 12.0)):
            if attempt == 2:
                # The first try ended on `first`; go via the other one.
                first, second = second, first
            self.cloud.switch(SWITCH_MANUAL)
            self.clock.sleep(pause)
            self.cloud.view(first["id"])
            sent = self.clock.now()
            seen_on = self.wait_until(lambda r: r["on"], timeout=40, every=2.0 if attempt == 1 else 5.0,
                                      first_wait=1.0 if attempt == 1 else pause)
            if seen_on is not None:
                cal["on_lag"] = round(seen_on["mono"] - sent, 1)
                cal["on_attempt"] = attempt
                break
            self.cloud.switch(SWITCH_OFF)
            self.clock.sleep(8)
        else:
            cal["on_lag"] = None
        if self.attended:
            cal["human_on"] = self.human.ask_lit(
                "The lights were just switched on. Are they lit?")
        if seen_on is not None:
            saw_first = self.wait_until(lambda r: r["eff_id"] == first["id"], timeout=20, every=2.0)
            self.cloud.view(second["id"])
            sent = self.clock.now()
            saw_second = self.wait_until(lambda r: r["eff_id"] == second["id"], timeout=30,
                                         every=2.0, first_wait=1.0)
            cal["view_lag"] = round(saw_second["mono"] - sent, 1) if saw_second else None
            cal["identify"] = bool(saw_first and saw_second)
            cal["identify_how"] = saw_second["how"] if saw_second else None
            self.can_identify = cal["identify"]
        self.cloud.switch(SWITCH_OFF)
        sent = self.clock.now()
        seen_off = self.wait_until(lambda r: r["on"] is False, timeout=40, every=2.0, first_wait=1.0)
        cal["off_lag"] = round(seen_off["mono"] - sent, 1) if seen_off else None
        if self.attended:
            cal["human_off"] = self.human.ask_lit("They were just switched off. Are they lit?")
        lags = [v for v in (cal.get("on_lag"), cal.get("view_lag"), cal.get("off_lag"))
                if isinstance(v, (int, float))]
        self.lag = cal["lag"] = max(lags) if lags else 3.0
        say("  Reported on after %s, effect change after %s, off after %s." % tuple(
            "%.0f s" % v if isinstance(v, (int, float)) else "never"
            for v in (cal.get("on_lag"), cal.get("view_lag"), cal.get("off_lag"))))
        if cal["on_lag"] is None:
            say("  ! The controller never reported itself on, even by the route that"
                " normally works. The run continues; the report will say what that means.")
        elif not self.can_identify:
            say("  ! The controller does not report which effect it is showing in a way that"
                " can be matched, so only on/off can be checked.")
        self.save_state()

    def run(self):
        cfg = self.cfg
        self.stage_cold()
        self.create_lab_effects()
        self.stage_calibrate()
        if self.attended:
            self.run_stage("Watched trials (please answer the questions)", self.plan_watched())
            if not self.human.gone:
                say("\n  That was the last question. You can leave it running now.")
        self.run_stage("What happens to lights that are already on", self.plan_while(1))
        self.run_stage("Turn-on matrix, round 1", self.plan_core(1))
        self.state["core_done"] = True
        self.save_state()
        say("\n  The main answer is in. Everything from here on adds certainty; Ctrl-C stops"
            " cleanly and still writes the report.")
        self.run_stage("Your other saved effects", self.plan_survey())
        self.run_stage("Variants: order, timing and polling", self.plan_variants(1))
        for rep in range(2, cfg["while_reps"] + 1):
            self.run_stage("Already-on tests, round %d" % rep, self.plan_while(rep))
        for rnd in range(2, cfg["rounds"] + 1):
            self.run_stage("Turn-on matrix, round %d" % rnd, self.plan_core(rnd))
        for rep in range(2, cfg["variant_reps"] + 1):
            self.run_stage("Variants, round %d" % rep, self.plan_variants(rep))
        self.stage_idle()
        self.run_stage("Staying on (polled like Home Assistant does)", self.plan_soak())
        self.run_stage("One of your effects, after re-saving it through the API",
                       self.plan_rewrite())

    # ----- putting things back -------------------------------------------- #

    def _put_back(self, send, done):
        """Send one change and see it arrive in the controller's effect list.

        The cloud answers success whether or not the controller carries a
        command out. The first long run against a real controller left a lab
        effect behind that way: two deletes sent 1.3 s apart, both answered
        success, only the first carried out. So every change is checked
        against the list, and sent again when it has not arrived there.
        """
        for attempt in range(TIDY_TRIES):
            if attempt:
                self.clock.sleep(TIDY_GAP)
            send()
            if self.wait_until(lambda rd: done(), timeout=TIDY_WAIT, every=TIDY_GAP,
                               first_wait=TIDY_GAP) is not None:
                return True
        return False

    def cleanup(self, as_found=False):
        """Restore brightness values, the last-shown effect and the switch state,
        and delete the lab's effects. Every change is checked, and sent again
        when the controller did not take it.

        ``as_found`` is for tidying up long after a run: the switch and the
        effect are then left as they are now, not as that run first found them.
        """
        say("\nPutting the controller back the way it was…")
        rd = self.read()
        if not rd["ok"]:
            self.clock.sleep(10)
            rd = self.read()
        if not rd["ok"]:
            # Nothing sent now could be checked, so nothing is sent.
            self.state["left"] = {
                "switch": None, "effect": None,
                "lab_effects_left": [e.get("name") for e in self.effects
                                     if e.get("name") in LAB_NAMES],
                "brightness_not_restored": [i.get("name")
                                            for i in self.state["restore"].values()],
            }
            self.save_state()
            say("  ! The controller could not be read (%s), so nothing was changed. Run this"
                " script again later with --cleanup %s" % (rd.get("err"), self.journal.dir))
            return
        original = self.state.get("original") or {}
        if as_found:
            original = {"switch": rd.get("switch"), "effect_id": rd.get("eff_id"),
                        "effect_name": rd.get("eff_name")}
        own = [e for e in self.effects if e.get("id") is not None
               and e.get("name") not in LAB_NAMES]
        target = next((e for e in own if e["id"] == original.get("effect_id")), None) \
            or next((e for e in own if e.get("name") == original.get("effect_name")), None) \
            or self.eff("F")
        if target is not None and target.get("name") in LAB_NAMES:
            target = own[0] if own else None
        leftovers = [e for e in self.effects if e.get("name") in LAB_NAMES
                     and e.get("id") is not None]
        on = bool(rd.get("on"))
        at_target = target is not None and rd.get("eff_id") == target.get("id")
        wanted = original.get("switch")
        wanted = SWITCH_OFF if wanted is None else wanted
        woke = False
        if not on and target is not None and (
                self.state["restore"] or leftovers or not at_target
                or wanted == SWITCH_MANUAL):
            # A controller that is on did everything it was sent, so that is
            # where the changes are made. It gets there by the route every
            # trial of the run started from. One that was found on is brought
            # back on in any case.
            say("  (the lights come on%s)" % (
                "" if wanted == SWITCH_MANUAL else " for a minute or two while this is done"))
            woke = True
            on = at_target = self.ensure_showing(target, {})
        repaint = False
        for key, info in list(self.state["restore"].items()):
            effect = next((e for e in self.effects if str(e.get("id")) == key), None)
            if effect is None:
                named = [e for e in self.effects if e.get("name") == info.get("name")]
                effect = named[0] if len(named) == 1 else None
            if effect is None or not isinstance(info.get("brightness"), int):
                continue
            payload = save_payload(effect, info["brightness"])
            if self._put_back(
                    lambda payload=payload: self.cloud.save(payload),
                    lambda payload=payload: any(
                        e.get("id") == payload["id"]
                        and e.get("brightness") == payload["brightness"]
                        for e in self.effects)):
                del self.state["restore"][key]
                repaint = repaint or (target is not None and payload["id"] == target.get("id"))
        if target is not None and on and (repaint or not at_target):
            # Leave the original effect as the last one shown, repainted if
            # its brightness was put back, by a change of effect.
            self.select_as_change(target, target["id"] if at_target else rd.get("eff_id"), 3.0)
            self.clock.sleep(TIDY_GAP)
        for effect in [e for e in self.effects if e.get("name") in LAB_NAMES
                       and e.get("id") is not None]:
            self._put_back(
                lambda effect=effect: self.cloud.delete(effect["id"]),
                lambda effect=effect: all(e.get("id") != effect["id"] for e in self.effects))
        if wanted in (SWITCH_OFF, SWITCH_TIMER) and (woke or not as_found):
            for attempt in (1, 2):
                if attempt == 2:
                    self.clock.sleep(TIDY_GAP)
                self.cloud.switch(wanted)
                if self.wait_until(lambda r: r["switch"] == wanted, timeout=12.0,
                                   every=TIDY_GAP, first_wait=2.0) is not None:
                    break
        rd = self.read()
        self.state["left"] = {
            "switch": rd.get("switch"),
            "effect": rd.get("eff_name"),
            "lab_effects_left": [e.get("name") for e in self.effects
                                 if e.get("name") in LAB_NAMES],
            "brightness_not_restored": [i.get("name") for i in self.state["restore"].values()],
        }
        self.save_state()
        left = self.state["left"]
        say("  Controller left %s%s." % (
            "off" if left["switch"] == 0 else "on" if left["switch"] else "in an unknown state",
            ", last effect '%s'" % left["effect"] if left["effect"] else ""))
        if left["lab_effects_left"] or left["brightness_not_restored"]:
            say("  ! Not everything could be put back: %s. Run this script again with"
                " --cleanup %s" % (
                    ", ".join(left["lab_effects_left"] + left["brightness_not_restored"]),
                    self.journal.dir))
        else:
            say("  Nothing of the lab's is left on it.")

    def meta(self):
        return {
            "version": VERSION, "device": self.device, "roles": self.roles,
            "calib": self.state["calib"], "anomalies": self.state["anomalies"],
            "notes": self.state["notes"], "original": self.state.get("original"),
            "depth": self.opts["depth"], "attended": self.attended,
            "effects": [describe_effect(e) for e in self.effects],
            "daily": self.detail.get("daily"), "calendar": self.detail.get("calendar"),
            "elapsed": self.clock.now() - self.started, "calls": self.cloud.calls,
            "tz": str(self.cloud.tz), "twin_of": self.state.get("twin_of"),
            "rewrote": self.state.get("rewrote"), "started": self.state.get("started"),
            "now": self.journal.stamp(), "left": self.state.get("left"),
            "unparseable": self.unparseable, "simulated": self.opts.get("simulate"),
            "stopped": self.state.get("stopped"),
            "core_done": bool(self.state.get("core_done")),
        }


# --------------------------------------------------------------------------- #
# Analysis: from trials to verdicts                                            #
# --------------------------------------------------------------------------- #

ROLE_ORDER = ("F", "H", "A", "A2", "T", "C", "X")
# Stages whose trials are looked at separately from the main matrix.
SIDE_STAGES = ("idle", "retry", "soak", "rewrite", "cold")

FIX_PLAIN = {
    "on_only": "send the power-on and nothing after it. The controller resumes its last"
               " effect by itself; the select that 1.4.0 adds is what breaks it",
    "on_view_same": "keep what 1.4.0 sends (power on, then select the last effect)",
    "view_on": "select the effect first and power on second",
    "on_view_view": "select the last effect twice after the power-on",
    "on_bounce": "after the power-on, select any other saved effect and then the wanted"
                 " one, so the wanted effect always arrives as a change of effect",
    "on_preview": "after the power-on, send the effect's pattern with effect/preview"
                  " instead of selecting it by id",
}
FIX_BRIGHT = {
    "save_on": "save the brightness first, then power on, with no select",
    "on_save_view": "keep the current order (power on, save, select)",
    "save_on_view": "save the brightness before the power-on, then power on and select",
    "on_preview": "power on, then send pattern and brightness together with effect/preview",
    "on_save_bounce": "power on, save the brightness, select any other effect, then the"
                      " wanted one",
}


def _grade(k, n):
    """PASS, FAIL or MIXED. One stray result in eight or more does not turn a
    clear pattern into a mixed one: the cloud drops the odd request anyway."""
    if n == 0:
        return "none"
    if k == n or (n >= 8 and k == n - 1):
        return "PASS"
    if k == 0 or (n >= 8 and k == 1):
        return "FAIL"
    return "MIXED"


def _frac(tally):
    return "%d of %d" % (tally["k"], tally["n"])


def _gap_text(gap):
    return "" if abs(gap - SPACING) < 1e-6 else ", %g s apart" % gap


def analyse(trials, meta):
    """Turn the trial records into grades, verdicts and a plain-English summary."""
    usable = [t for t in trials
              if t.get("out") and t["out"]["cat"] == "ok" and "on_final" in t["out"]]
    confirmed = [t for t in usable if t["setup"].get("ok", True)]
    # If the starting state could mostly not be confirmed, the confirmation is
    # what is broken, not the trials: use them all and say so.
    loose = bool(usable) and len(confirmed) < 0.5 * len(usable)
    pool = usable if loose else confirmed

    # --- do the lights match what the controller reports? ------------------
    concord = {"on_lit": 0, "on_dark": 0, "off_lit": 0, "off_dark": 0}
    wrong_on, wrong_off = set(), set()

    def kind_of(t):
        """Trials whose reports stand or fall together: the same family of
        commands, sent to a controller that was recently used or long idle."""
        return (RECIPES[t["recipe"]].family, t["stage"] in ("cold", "idle"))

    for t in usable:
        seen = t["out"].get("human_late")
        if seen is None:
            continue
        key = ("on" if t["out"]["on_final"] else "off") + ("_lit" if seen else "_dark")
        concord[key] += 1
        if key == "on_dark":
            wrong_on.add(kind_of(t))
        elif key == "off_lit":
            wrong_off.add(kind_of(t))
    cal = meta.get("calib") or {}
    if cal.get("human_on") is not None and cal.get("on_lag") is not None:
        concord["on_lit" if cal["human_on"] else "on_dark"] += 1
    if cal.get("human_off") is not None and cal.get("off_lag") is not None:
        concord["off_lit" if cal["human_off"] else "off_dark"] += 1

    def came_on(t):
        """Did it end up on? Yes when the controller reports itself on at the
        end and nobody watching saw the lights dark. Lights that are lit while
        the controller reports off do not count: Home Assistant would show
        them as off. Where a report of "on" has already been caught over dark
        lights, for this kind of trial, an unwatched "on" counts as unknown."""
        if not t["out"]["on_final"]:
            return False
        seen = t["out"].get("human_late")
        if seen is not None:
            return seen
        if kind_of(t) in wrong_on:
            return None
        return True

    def sel(recipe, gap=SPACING, quiet=False, stage=None, names=None):
        out = []
        for t in pool:
            if t["recipe"] != recipe or (gap is not None and abs(t["gap"] - gap) > 1e-6):
                continue
            if names is not None and t["effect"] not in names:
                continue
            if stage is not None:
                if t["stage"] != stage:
                    continue
            elif (t["stage"] in SIDE_STAGES or bool(t["quiet"]) != quiet
                  or t["dwell"] > 60 or t["poll"]):
                continue
            out.append(t)
        return out

    def tally(ts):
        values = [came_on(t) for t in ts]
        k = sum(1 for v in values if v is True)
        n = sum(1 for v in values if v is not None)
        return {"k": k, "n": n, "grade": _grade(k, n), "unknown": len(values) - n}

    def grade_of(recipe, gap=SPACING, **kw):
        return tally(sel(recipe, gap, **kw))

    def per_effect(recipe, gap=SPACING):
        groups = {}
        for t in sel(recipe, gap):
            if t["role"] != "CUR":
                groups.setdefault(t["effect"], []).append(t)
        return {name: tally(ts) for name, ts in groups.items()}

    grades = {
        "control": grade_of("on_view_other"),
        "ha_plain": grade_of("on_view_same"),
        "ha_bright": tally(sel("on_save_view") + sel("on_resave_view")),
        "on_only": grade_of("on_only"),
        "double": grade_of("on_view_view"),
        "bounce": grade_of("on_bounce"),
        "preview": grade_of("on_preview"),
        "reselect_while_on": grade_of("w_view_same"),
        "save_while_on": grade_of("w_save"),
        "stay_on_control": grade_of("w_nothing"),
        "stay_off_control": grade_of("control_none"),
    }
    plain, bright, control = grades["ha_plain"], grades["ha_bright"], grades["control"]
    verdicts = []

    # --- is it repeatable at all? -------------------------------------------
    cells = {}
    for t in pool:
        if t["stage"] not in SIDE_STAGES and came_on(t) is not None:
            cells.setdefault((t["recipe"], t["gap"], t["effect"], bool(t["quiet"])),
                             []).append(came_on(t))
    repeated = [values for values in cells.values() if len(values) >= 2]
    disagree = sum(1 for values in repeated if len(set(values)) > 1)
    # A starting state that is reached for an effect on some tries and not on
    # others is the same thing seen from the other side.
    starts = {}
    for t in usable:
        starts.setdefault(t["effect"], set()).add(bool(t["setup"].get("ok", True)))
    shaky_start = (bool(usable) and len(confirmed) <= 0.85 * len(usable)
                   and sum(1 for seen in starts.values() if len(seen) == 2) >= 2)
    noisy = (len(repeated) >= 5 and disagree >= 0.2 * len(repeated)) or shaky_start
    causes_judged = ("effect_dependent", "same_effect_trigger", "reselect_turns_off",
                     "power_on_dark_reselect_ignored", "api_copy_differs", "api_resave_breaks",
                     "timing", "polling", "save_disturbs", "idle")
    flags = {"polluted": False}

    def verdict(key, title, value, why):
        if noisy and key in causes_judged:
            value = "UNCLEAR"
            why = ("The same commands gave different results from one try to the next, so"
                   " no pattern can be read from them.")
        elif loose and key in causes_judged:
            value = "UNCLEAR"
            why = ("The controller could not be brought to a confirmed starting state, so"
                   " this cannot be judged.")
        elif flags["polluted"] and key in causes_judged and key != "polling":
            value = "UNCLEAR"
            why = ("Every trial behind this was read back within seconds, and reading back"
                   " is itself what breaks the turn-on.")
        verdicts.append({"id": key, "title": title, "verdict": value, "why": why})
        return value

    # --- polling --------------------------------------------------------------
    watched_vs_quiet = []
    for recipe in ("on_view_same", "on_view_other", "on_save_view"):
        loud, hush = grade_of(recipe), grade_of(recipe, quiet=True)
        if loud["n"] and hush["n"]:
            watched_vs_quiet.append((recipe, loud, hush))
    poll_mid = grade_of("on_poll_view")
    flips = [(r, a, b) for r, a, b in watched_vs_quiet
             if {a["grade"], b["grade"]} == {"PASS", "FAIL"}]
    mid_text = ""
    if poll_mid["n"] and plain["grade"] == "PASS" and poll_mid["grade"] == "FAIL":
        mid_text = ("A poll between the power-on and the select: %s came on, against %s"
                    " without." % (_frac(poll_mid), _frac(plain)))
    # A trial that is "left alone" differs from the others in two ways: the
    # controller is not asked for its state while it is off, before the
    # commands, and it is not read back within seconds after them. Where some
    # turn-on works while being read back, the reading back is not what stops
    # the others, and their results stand: Home Assistant polls a controller
    # that is off just the same.
    read_back_ok = [g for g in (control, plain, grades["double"], grades["bounce"])
                    if g["grade"] == "PASS" and g["n"] >= 2]
    poll_text = ""
    if flips and not read_back_ok:
        r, a, b = flips[0]
        v_obs = verdict("polling", "Reading the controller's state disturbs it", "SUPPORTED",
                        "%s: %s came on when read back within seconds, %s when left alone for"
                        " %d s." % (r, _frac(a), _frac(b), OBS_QUIET[0]))
    elif flips:
        r, a, b = flips[0]
        poll_text = ("%s: %s came on after the controller had been asked for its state while"
                     " it was off, %s when it had been left alone since it was switched off.%s"
                     % (r, _frac(a), _frac(b), " " + mid_text if mid_text else ""))
        # One trial is a hint. Two that agree are a finding.
        weight = sum(b["n"] for _, _, b in flips) + (poll_mid["n"] if mid_text else 0)
        v_obs = verdict("polling", "Reading the controller's state disturbs it",
                        "SUPPORTED" if weight >= 2 else "LIKELY",
                        poll_text + " Being read back afterwards is not what does it: other"
                        " turn-ons came on while read back within seconds (%s)."
                        % _frac(read_back_ok[0]))
    elif mid_text:
        poll_text = mid_text
        v_obs = verdict("polling", "Reading the controller's state disturbs it",
                        "SUPPORTED" if poll_mid["n"] >= 2 else "LIKELY", mid_text)
    elif watched_vs_quiet and all(a["grade"] == b["grade"] for _, a, b in watched_vs_quiet):
        v_obs = verdict("polling", "Reading the controller's state disturbs it", "REFUTED",
                        "Same outcome whether it was read back within seconds or left alone for"
                        " %d s (%s)." % (OBS_QUIET[0],
                                         ", ".join(r for r, _, _ in watched_vs_quiet)))
    else:
        v_obs = verdict("polling", "Reading the controller's state disturbs it", "UNCLEAR",
                        "Not tested yet." if not watched_vs_quiet else "Mixed results.")
    flags["polluted"] = bool(flips) and not read_back_ok and v_obs == "SUPPORTED"
    polluted = flags["polluted"]

    # --- does it depend on the effect? --------------------------------------
    dep = {}
    for recipe in ("on_view_same", "on_only"):
        per = per_effect(recipe)
        dep[recipe] = {
            "per": per,
            "pass": sorted(n for n, g in per.items() if g["grade"] == "PASS"),
            "fail": sorted(n for n, g in per.items() if g["grade"] == "FAIL"),
        }
    def repeated_on_both_sides(d):
        return (any(d["per"][n]["n"] >= 2 for n in d["pass"])
                and any(d["per"][n]["n"] >= 2 for n in d["fail"]))

    split = [] if noisy else [r for r, d in dep.items() if repeated_on_both_sides(d)]
    tested = max((len(d["per"]) for d in dep.values()), default=0)
    uniform = all(len({g["grade"] for g in d["per"].values() if g["n"]}) <= 1
                  for d in dep.values())
    if split:
        d = dep[split[0]]
        v_dep = verdict(
            "effect_dependent", "It depends on which effect was showing last", "SUPPORTED",
            "With '%s': on after %s; off after %s." % (
                RECIPES[split[0]].text.split(" (")[0], ", ".join(d["pass"]), ", ".join(d["fail"])))
    elif tested >= 2 and uniform:
        v_dep = verdict("effect_dependent", "It depends on which effect was showing last",
                        "REFUTED", "The same result for all %d effects tested." % tested)
    else:
        v_dep = verdict("effect_dependent", "It depends on which effect was showing last",
                        "UNCLEAR", "Not enough effects tested, or mixed results within an effect.")
    # When only some effects fail, the questions about *how* it fails are
    # asked of those effects alone.
    scope = set(dep[split[0]]["fail"]) if split else None
    g_plain = grade_of("on_view_same", names=scope)
    g_only = grade_of("on_only", names=scope)
    g_resel = grade_of("w_view_same", names=scope)
    g_ctl = grade_of("on_view_other", names=scope)

    # --- the same effect as the trigger -------------------------------------
    if g_plain["n"] < 2 or g_ctl["n"] < 2:
        verdict("same_effect_trigger", "Selecting the effect it already holds is the"
                " trigger", "UNCLEAR", "Not tested yet.")
    elif g_plain["grade"] == "PASS":
        verdict("same_effect_trigger", "Selecting the effect it already holds is the"
                " trigger", "REFUTED",
                "Power on + select the last effect brought the lights on %s times."
                % _frac(g_plain))
    elif g_ctl["grade"] == "PASS" and g_plain["k"] * 2 <= g_plain["n"]:
        verdict("same_effect_trigger", "Selecting the effect it already holds is the"
                " trigger", "SUPPORTED",
                "Same commands, same timing: selecting the last effect brought the lights on"
                " %s times, selecting a different one %s times."
                % (_frac(g_plain), _frac(g_ctl)))
    elif g_ctl["grade"] == "FAIL":
        verdict("same_effect_trigger", "Selecting the effect it already holds is the"
                " trigger", "REFUTED",
                "Selecting a different effect fails just the same (%s)." % _frac(g_ctl))
    else:
        verdict("same_effect_trigger", "Selecting the effect it already holds is the"
                " trigger", "UNCLEAR", "Last effect %s, different effect %s."
                % (_frac(g_plain), _frac(g_ctl)))

    # --- how a re-select fails ----------------------------------------------
    stay = tally([t for t in confirmed if t["recipe"] == "w_nothing"])
    if g_resel["n"] < 2:
        v_toggle = verdict("reselect_turns_off", "Selecting the showing effect switches the"
                           " lights off", "UNCLEAR", "Not tested yet.")
    elif stay["n"] and stay["grade"] != "PASS":
        v_toggle = verdict("reselect_turns_off", "Selecting the showing effect switches the"
                           " lights off", "UNCLEAR",
                           "Lit lights went off even when nothing was sent (%s stayed on), so"
                           " this cannot be pinned on the select." % _frac(stay))
    elif g_resel["grade"] == "FAIL":
        v_toggle = verdict("reselect_turns_off", "Selecting the showing effect switches the"
                           " lights off", "SUPPORTED",
                           "Lights that were on stayed on %s times after their own effect was"
                           " selected again." % _frac(g_resel))
    elif g_resel["grade"] == "PASS":
        v_toggle = verdict("reselect_turns_off", "Selecting the showing effect switches the"
                           " lights off", "REFUTED",
                           "Lights that were on stayed on %s times." % _frac(g_resel))
    else:
        v_toggle = verdict("reselect_turns_off", "Selecting the showing effect switches the"
                           " lights off", "UNCLEAR", "Stayed on %s times." % _frac(g_resel))

    slow = tally(sel("on_view_same", 5.0, names=scope) + sel("on_view_same", 15.0, names=scope))
    if min(g_only["n"], g_plain["n"], g_resel["n"]) < 2:
        v_dark = verdict("power_on_dark_reselect_ignored", "Power-on alone leaves it dark, and"
                         " re-selecting the same effect is ignored", "UNCLEAR", "Not tested yet.")
    elif g_only["grade"] == "PASS" or g_plain["grade"] == "PASS" or g_resel["grade"] == "FAIL":
        v_dark = verdict("power_on_dark_reselect_ignored", "Power-on alone leaves it dark, and"
                         " re-selecting the same effect is ignored", "REFUTED",
                         "Power on alone: %s came on. Power on + select: %s came on. Re-select while on:"
                         " %s stayed on." % (_frac(g_only), _frac(g_plain), _frac(g_resel)))
    elif slow["n"] and slow["grade"] == "PASS":
        v_dark = verdict("power_on_dark_reselect_ignored", "Power-on alone leaves it dark, and"
                         " re-selecting the same effect is ignored", "REFUTED",
                         "The re-select is not ignored: sent 5 s or more after the power-on it"
                         " works (%s came on)." % _frac(slow))
    elif g_only["grade"] == "FAIL" and g_plain["grade"] == "FAIL" and g_resel["grade"] == "PASS":
        v_dark = verdict("power_on_dark_reselect_ignored", "Power-on alone leaves it dark, and"
                         " re-selecting the same effect is ignored", "SUPPORTED",
                         "Power on alone: %s came on. Power on + select the last effect: %s came on."
                         " Selecting the showing effect while on changes nothing (%s stayed on)."
                         % (_frac(g_only), _frac(g_plain), _frac(g_resel)))
    else:
        v_dark = verdict("power_on_dark_reselect_ignored", "Power-on alone leaves it dark, and"
                         " re-selecting the same effect is ignored", "UNCLEAR",
                         "Power on alone: %s came on. Power on + select: %s came on."
                         % (_frac(g_only), _frac(g_plain)))

    only = grades["on_only"]
    restores = {"PASS": "YES", "FAIL": "NO", "MIXED": "SOMETIMES", "none": "UNKNOWN"}[only["grade"]]
    if dep["on_only"]["pass"] and dep["on_only"]["fail"]:
        restores = "DEPENDS ON THE EFFECT"
    verdict("power_on_restores", "Power-on alone brings the last effect back", restores,
            "%s came on." % _frac(only) if only["n"] else "Not tested yet.")

    # --- API-written effects -------------------------------------------------
    roles = meta.get("roles") or {}
    name_a = (roles.get("A") or {}).get("name") or meta.get("twin_of")
    twin_rows = []
    for recipe in ("on_view_same", "on_only"):
        a, t = dep[recipe]["per"].get(meta.get("twin_of") or name_a), dep[recipe]["per"].get(LAB_COPY)
        if a and t and a["n"] and t["n"]:
            twin_rows.append((recipe, a, t))
    if not twin_rows:
        v_twin = verdict("api_copy_differs", "An API-created copy behaves differently from the"
                         " original", "UNCLEAR", "Not tested.")
    elif any(a["grade"] == "PASS" and t["grade"] == "FAIL" for _, a, t in twin_rows):
        v_twin = verdict("api_copy_differs", "An API-created copy behaves differently from the"
                         " original", "SUPPORTED",
                         "'%s' comes back (%s); its copy written through the API does not (%s)."
                         % (meta.get("twin_of"), _frac(twin_rows[0][1]), _frac(twin_rows[0][2])))
    elif all(a["grade"] == t["grade"] for _, a, t in twin_rows):
        v_twin = verdict("api_copy_differs", "An API-created copy behaves differently from the"
                         " original", "REFUTED",
                         "'%s' and its API-written copy behave the same (%s and %s)."
                         % (meta.get("twin_of"), _frac(twin_rows[0][1]), _frac(twin_rows[0][2])))
    else:
        v_twin = verdict("api_copy_differs", "An API-created copy behaves differently from the"
                         " original", "UNCLEAR", "Original %s, copy %s."
                         % (_frac(twin_rows[0][1]), _frac(twin_rows[0][2])))

    rewrite_useful = False
    if name_a:
        a_fine = any(dep[r]["per"].get(name_a, {}).get("grade") == "PASS" for r in dep)
        others_fail = any(
            dep[r]["per"].get((roles.get(role) or {}).get("name"), {}).get("grade") == "FAIL"
            for r in dep for role in ("F", "H"))
        rewrite_useful = a_fine and others_fail
    after = [t for t in pool if t["stage"] == "rewrite"]
    if after:
        rows = []
        for recipe in ("on_view_same", "on_only"):
            before = dep[recipe]["per"].get(name_a)
            now = tally([t for t in after if t["recipe"] == recipe])
            if before and before["n"] and now["n"]:
                rows.append((before, now))
        if any(b["grade"] == "PASS" and n["grade"] == "FAIL" for b, n in rows):
            verdict("api_resave_breaks", "Re-saving an effect through the API is what breaks it",
                    "SUPPORTED", "'%s' came back %s times before it was re-saved, unchanged,"
                    " through the API, and %s times after." % (name_a, _frac(rows[0][0]),
                                                               _frac(rows[0][1])))
        elif rows and all(b["grade"] == n["grade"] for b, n in rows):
            verdict("api_resave_breaks", "Re-saving an effect through the API is what breaks it",
                    "REFUTED", "'%s' behaved the same before (%s) and after (%s) the re-save."
                    % (name_a, _frac(rows[0][0]), _frac(rows[0][1])))
        else:
            verdict("api_resave_breaks", "Re-saving an effect through the API is what breaks it",
                    "UNCLEAR", "Mixed results.")

    # --- timing ---------------------------------------------------------------
    timing_hits, timing_same = [], []
    for recipe, gaps in (("on_view_same", (SPACING, 5.0, 15.0)), ("on_save_view", (SPACING, 5.0)),
                         ("on_bounce", (SPACING, 3.0))):
        seen = [(gap, grade_of(recipe, gap, names=scope)) for gap in gaps]
        seen = [(gap, g) for gap, g in seen if g["n"]]
        if len(seen) < 2:
            continue
        short = seen[0]
        better = [(gap, g) for gap, g in seen[1:] if g["grade"] == "PASS"]
        if short[1]["grade"] != "PASS" and better:
            timing_hits.append("%s: %s came on at %g s apart, %s at %g s"
                               % (recipe, _frac(short[1]), short[0], _frac(better[0][1]),
                                  better[0][0]))
        elif len({g["grade"] for _, g in seen}) == 1:
            timing_same.append("%s: %s at every spacing (%s)" % (
                recipe, seen[0][1]["grade"].lower(),
                ", ".join("%g s" % gap for gap, _ in seen)))
    if timing_hits:
        v_timing = verdict("timing", "Commands sent too soon after the power-on are the problem",
                           "SUPPORTED", "; ".join(timing_hits) + ".")
    elif timing_same:
        v_timing = verdict("timing", "Commands sent too soon after the power-on are the problem",
                           "REFUTED", "; ".join(timing_same) + ".")
    else:
        v_timing = verdict("timing", "Commands sent too soon after the power-on are the problem",
                           "UNCLEAR", "Not enough spacings tested yet.")

    # --- saving ---------------------------------------------------------------
    g_bright = tally(sel("on_save_view", names=scope) + sel("on_resave_view", names=scope))
    wsave = grades["save_while_on"]
    if g_bright["n"] < 2 or g_plain["n"] < 2:
        v_save = verdict("save_disturbs", "Saving an effect around the power-on is the problem",
                         "UNCLEAR", "Not tested yet.")
    elif (g_plain["grade"] == "PASS" and g_bright["grade"] != "PASS") or (
            wsave["n"] and wsave["grade"] == "FAIL" and stay["grade"] == "PASS"):
        v_save = verdict("save_disturbs", "Saving an effect around the power-on is the problem",
                         "SUPPORTED",
                         "Power on + select: %s came on. With a save in between: %s came on. Saving"
                         " while on: %s stayed on." % (_frac(g_plain), _frac(g_bright),
                                                      _frac(wsave)))
    else:
        v_save = verdict("save_disturbs", "Saving an effect around the power-on is the problem",
                         "REFUTED", "Power on + select: %s came on; with a save in between: %s came on."
                         % (_frac(g_plain), _frac(g_bright)))

    # --- long idle --------------------------------------------------------------
    idle_rows = []
    for t in pool:
        if t["stage"] == "idle":
            idle_rows.append({
                "minutes": int(t["dwell"] // 60), "recipe": t["recipe"], "gap": t["gap"],
                "lit": came_on(t), "reported": t["out"]["on_final"], "silent": t.get("silent"),
                "warm": grade_of(t["recipe"], t["gap"])["grade"]})
    cold = [t for t in usable if t["stage"] == "cold"]
    # Nobody watches these, so the controller's own report has to do, even
    # where it has been caught out: "reports on when recently used, off after
    # a long wait" is a difference either way.
    idle_bad = [r for r in idle_rows if not r["reported"] and r["warm"] == "PASS"]
    retry = tally([t for t in pool if t["stage"] == "retry"])
    idle_text = ""
    if idle_bad:
        parts = []
        for recipe in sorted({r["recipe"] for r in idle_bad}):
            bad = sorted({r["minutes"] for r in idle_bad if r["recipe"] == recipe})
            good = sorted({r["minutes"] for r in idle_rows
                           if r["recipe"] == recipe and r["reported"]})
            parts.append("`%s` works when the controller was used recently, but failed after"
                         " %s min off%s" % (recipe, ", ".join(str(m) for m in bad),
                                           " (it still worked after %s min)" % ", ".join(
                                               str(m) for m in good) if good else ""))
        idle_text = "; ".join(parts) + "."
        if retry["n"]:
            idle_text += " Sending the same commands again straight away: %s came on." % _frac(retry)
    if not idle_rows:
        v_idle = verdict("idle", "A long time off makes it fail", "UNCLEAR", "Not tested yet.")
    elif idle_bad:
        v_idle = verdict("idle", "A long time off makes it fail", "SUPPORTED", idle_text)
    elif all(r["reported"] for r in idle_rows):
        v_idle = verdict("idle", "A long time off makes it fail", "REFUTED",
                         "Lit every time after %s off." % ", ".join(
                             sorted({"%d min" % r["minutes"] for r in idle_rows},
                                    key=lambda s: int(s.split()[0]))))
    else:
        v_idle = verdict("idle", "A long time off makes it fail", "UNCLEAR",
                         "The recipe used fails when warm too, or the result could not be read.")

    # --- something else at work ---------------------------------------------------
    stay_off = tally([t for t in confirmed if t["recipe"] == "control_none"])
    moved = [a for a in meta.get("anomalies") or [] if a.get("kind") == "changed_during_preflight"]
    drift = [a for a in meta.get("anomalies") or [] if a.get("kind") == "changed_between_trials"]
    # A lost command leaves the controller as it was. A change of state long
    # after the last command, in a trial whose repeats do not show it, is
    # something else acting: a schedule, an automation, the app.
    settle = max(30.0, 3.0 * float((meta.get("calib") or {}).get("lag") or 0))
    flips = {}
    for t in usable:
        good = [x for x in t.get("samples") or [] if x.get("ok") and x.get("on") is not None]
        seen = {("on" if b["on"] else "off") for a, b in zip(good, good[1:])
                if a["t"] >= settle and a["on"] != b["on"]}
        flips.setdefault((t["recipe"], t["gap"], bool(t["quiet"])), []).append(seen)
    stray = {"on": 0, "off": 0}
    for cell in flips.values():
        for way in ("on", "off"):
            hits = sum(1 for seen in cell if way in seen)
            if hits and (len(cell) >= 3 and hits * 2 < len(cell)):
                stray[way] += hits
    drift_on = sum(1 for a in drift if a.get("now") == "on")
    unprompted = stray["on"] + stray["off"] + len(drift)
    controls_hit = stay_off["k"] or (stay["n"] and stay["k"] < stay["n"])
    if controls_hit or moved or stray["on"] + drift_on >= 2 or unprompted >= 3:
        v_ext = verdict("interference", "Something else is switching the controller", "SUPPORTED",
                        "With nothing sent: stayed off %d of %d, stayed on %s%s%s." % (
                            stay_off["n"] - stay_off["k"], stay_off["n"], _frac(stay),
                            "; state changed during the opening check" if moved else "",
                            "; %d more changes of state were seen long after the last command"
                            " (%d of them a switch-on)" % (unprompted, stray["on"] + drift_on)
                            if unprompted else ""))
    elif stay_off["n"] or stay["n"]:
        v_ext = verdict("interference", "Something else is switching the controller", "REFUTED",
                        "With nothing sent it stayed off %d of %d and stayed on %s.%s" % (
                            stay_off["n"] - stay_off["k"], stay_off["n"], _frac(stay),
                            " (%d state changes between trials were seen, long after the last"
                            " command.)" % len(drift) if drift else ""))
    else:
        v_ext = verdict("interference", "Something else is switching the controller", "UNCLEAR",
                        "Not tested yet.")

    # --- can the reports be trusted ------------------------------------------------
    eyes = sum(concord.values())
    only_unpowered = (wrong_on | wrong_off) and all(
        family == "noon" for family, _ in wrong_on | wrong_off)
    if not eyes:
        verdict("reports_match_lights", "The controller's reports match the lights",
                "UNKNOWN", "Nobody watched the lights, so every result here is what the"
                " controller reported about itself.")
    elif only_unpowered:
        verdict("reports_match_lights", "The controller's reports match the lights",
                "PARTLY", "They agreed in %d checks by eye. The exception: an effect"
                " selected without a power-on lights the strip while the controller"
                " goes on reporting itself off (%d times)."
                % (concord["on_lit"] + concord["off_dark"],
                   concord["on_dark"] + concord["off_lit"]))
    elif concord["on_dark"] or concord["off_lit"]:
        verdict("reports_match_lights", "The controller's reports match the lights",
                "NO", "Reported on but dark: %d. Reported off but lit: %d. Matching: %d."
                % (concord["on_dark"], concord["off_lit"],
                   concord["on_lit"] + concord["off_dark"]))
    else:
        verdict("reports_match_lights", "The controller's reports match the lights",
                "YES", "All %d checks by eye agreed with the report." % eyes)

    # --- preview ----------------------------------------------------------------------
    prev = grades["preview"]
    prev_bright = [t["out"].get("bright_ok") for t in sel("on_preview")]
    verdict("preview_works", "Power on + effect/preview lights it",
            {"PASS": "YES", "FAIL": "NO", "MIXED": "SOMETIMES", "none": "UNKNOWN"}[prev["grade"]],
            "%s came on; brightness reported as applied in %d of %d." % (
                _frac(prev), sum(1 for b in prev_bright if b), sum(1 for b in prev_bright
                                                                  if b is not None))
            if prev["n"] else "Not tested yet.")

    # --- what works ---------------------------------------------------------------------
    def candidate(recipe, gap, need_bright):
        ts = sel(recipe, gap)
        g = tally(ts)
        wrong = sum(1 for t in ts if came_on(t) and t["out"].get("effect_ok") is False)
        dim = sum(1 for t in ts if t["out"].get("bright_ok") is False)
        need = 8 if noisy else 2
        ok = g["grade"] == "PASS" and not wrong and g["n"] >= need \
            and not (need_bright and dim)
        return {"recipe": recipe, "gap": gap, "k": g["k"], "n": g["n"], "grade": g["grade"],
                "wrong_effect": wrong, "brightness_missed": dim, "ok": ok}

    plain_rows = [candidate(r, g, False) for r, g in TURN_ON_CANDIDATES]
    bright_rows = [candidate(r, g, True) for r, g in BRIGHTNESS_CANDIDATES]
    best_plain = next((c for c in plain_rows if c["ok"]), None)
    best_bright = next((c for c in bright_rows if c["ok"]), None)

    # --- the summary --------------------------------------------------------------------
    bullets = []
    # Until the first full round of the matrix is in, a cause cannot be named.
    unfinished = not meta.get("core_done", True)
    if len(pool) < 4:
        bullets.append("Not enough trials yet to say anything.")
    else:
        if v_ext == "SUPPORTED":
            bullets.append(
                "Something other than this script switched the controller during the run%s."
                " Make sure the Trimlight integration is disabled in Home Assistant, the"
                " Trimlight app is closed and no schedule is active on the controller, then"
                " run it again." % (
                    ": the lights changed state by themselves, long after the last command, and"
                    " the same commands gave different results in %d of the %d cases tried more"
                    " than once. No cause can be read from this run" % (disagree, len(repeated))
                    if noisy else ", so the results may be polluted"))
        elif noisy:
            bullets.append(
                "The controller is not repeatable: the very same commands, from the very same"
                " starting point, gave different results in %d of the %d cases tried more"
                " than once, and the starting point itself could not be reached in %d of %d"
                " trials. Commands are being lost somewhere between Trimlight's cloud and the"
                " controller, which no ordering of commands can fix."
                % (disagree, len(repeated), len(usable) - len(confirmed), len(usable)))
        if loose:
            bullets.append(
                "The controller could mostly not be brought to a confirmed starting state"
                " (on and showing a chosen effect), so every trial is counted as it came.")
        if concord["on_dark"]:
            bullets.append(
                "The controller reported itself on while you saw the lights dark, %d times."
                " For those kinds of command, only what you saw is counted."
                % concord["on_dark"])
        if concord["off_lit"] and not only_unpowered:
            bullets.append(
                "%d times you saw the lights lit while the controller reported itself off."
                " Those count as failures here: Home Assistant would show the light as off."
                % concord["off_lit"])
        if plain["n"]:
            bullets.append({
                "FAIL": "Reproduced: Home Assistant's plain turn-on (power on, then select the"
                        " effect it was last showing) does not work: %s came on.",
                "MIXED": "Home Assistant's plain turn-on (power on, then select the effect it"
                         " was last showing) " + ("works for some effects and not for others"
                                                  if v_dep == "SUPPORTED" else "is unreliable")
                         + ": %s came on.",
                "PASS": "Home Assistant's plain turn-on (power on, then select the effect it"
                        " was last showing) worked here: %s came on.",
            }[plain["grade"]] % _frac(plain))
        if bright["n"] and bright["grade"] != plain["grade"]:
            bullets.append({
                "FAIL": "Turning on with an effect and a brightness (power on, save, select)"
                        " does not work: %s came on.",
                "MIXED": "Turning on with an effect and a brightness is unreliable: %s came on.",
                "PASS": "Turning on with an effect and a brightness worked: %s came on.",
            }[bright["grade"]] % _frac(bright))
        elif bright["n"] and bright["grade"] != "PASS":
            bullets.append("Turning on with an effect and a brightness (power on, save, select)"
                           " fails the same way: %s came on." % _frac(bright))
        causes = 0
        if polluted:
            causes += 1
            hush = tally(sel("on_view_same", quiet=True) + sel("on_save_view", quiet=True))
            bullets.append("Cause: reading the controller's state within seconds of a command"
                           " undoes the command. Left alone for 100 s, Home Assistant's own"
                           " turn-on commands worked (%s came on). Home Assistant polls every"
                           " 30 s, so a poll landing right after a turn-on kills it."
                           % _frac(hush))
        elif v_obs in ("SUPPORTED", "LIKELY"):
            bullets.append("%s a status request, which is what Home Assistant's poll sends"
                           " every 30 s, changes what a controller that is off does with the"
                           " commands that follow. %s Every other trial here was made on a"
                           " controller that had been asked for its state while off, which is"
                           " the situation Home Assistant is in."
                           % ("Found:" if v_obs == "SUPPORTED" else "One trial suggests that",
                              poll_text))
        save_is_timing = (v_timing == "SUPPORTED" and v_save == "SUPPORTED"
                          and plain["grade"] == "PASS"
                          and any(hit.startswith("on_save_view") for hit in timing_hits))
        if save_is_timing:
            causes += 1
            hit = next(hit for hit in timing_hits if hit.startswith("on_save_view"))
            bullets.append("Cause: the save between the power-on and the select, when the"
                           " three are sent 0.3 s apart. Power on + select lights it (%s came"
                           " on); with the save in between it does not (%s); and the same"
                           " three commands further apart work (%s)."
                           % (_frac(g_plain), _frac(g_bright), hit))
        elif v_timing == "SUPPORTED" and plain["grade"] == "PASS":
            causes += 1
            bullets.append("Cause: timing. Commands sent 0.3 s apart after the power-on do not"
                           " all take effect; the same commands spaced further apart work"
                           " (%s)." % timing_hits[0])
        elif v_timing == "SUPPORTED":
            causes += 1
            bullets.append("Cause: timing. A command sent 0.3 s after the power-on is lost or"
                           " undoes it; the same commands spaced further apart work (%s)."
                           % timing_hits[0])
        if not causes and not noisy and control["n"] and control["grade"] != "PASS":
            causes += 1
            if control["grade"] == "FAIL":
                bullets.append(
                    "Even the route that normally works (power on, select a different effect)"
                    " does not work either: %s came on. Nothing sent through Trimlight's cloud is"
                    " lighting this controller: that is a controller or cloud fault, not a"
                    " question of which commands are sent." % _frac(control))
            else:
                bullets.append(
                    "Commands are being lost at random: even the route that normally works"
                    " (power on, select a different effect) brought the lights on only %s times. No"
                    " ordering of commands can fix that; it points at the controller's link"
                    " to Trimlight's cloud." % _frac(control))
        if v_dep == "SUPPORTED":
            causes += 1
            d = dep[split[0]]
            line = ("It depends on the effect that was showing last. These come back: %s."
                    " These stay dark: %s." % (", ".join(d["pass"]), ", ".join(d["fail"])))
            if v_twin == "SUPPORTED":
                line += (" A copy of a working effect, written through the API, stays dark"
                         " too: effects saved through the API are the ones the controller"
                         " cannot bring back.")
            bullets.append(line)
        if v_toggle == "SUPPORTED":
            causes += 1
            bullets.append(
                "Cause: selecting the effect the controller is already showing switches it"
                " OFF (lit lights stayed on %s times). After a power-on the controller resumes"
                " its last effect by itself, and Home Assistant's follow-up select of that"
                " same effect turns it straight back off." % _frac(g_resel))
        if v_dark == "SUPPORTED":
            causes += 1
            bullets.append(
                "Cause: a power-on by itself leaves the strip dark (%s came on), and selecting the"
                " effect the controller already holds is ignored (%s came on). Only a change of"
                " effect lights it." % (_frac(g_only), _frac(g_plain)))
        if only["grade"] == "FAIL" and v_dark != "SUPPORTED" and not polluted and not noisy \
                and v_dep != "SUPPORTED" and control["grade"] == "PASS":
            bullets.append("A power-on by itself does not light the strip (%s came on); it"
                           " needs an effect command after it." % _frac(only))
        if v_save == "SUPPORTED" and v_toggle != "SUPPORTED" and v_dark != "SUPPORTED" \
                and not save_is_timing:
            causes += 1
            bullets.append("Cause: the save. Power on + select lights it (%s), but with a save"
                           " in between it does not (%s)." % (_frac(g_plain), _frac(g_bright)))
        if v_idle == "SUPPORTED":
            causes += 1
            bullets.append("Cause: time spent off. " + idle_text)
        failing = plain["grade"] in ("FAIL", "MIXED") or bright["grade"] in ("FAIL", "MIXED")
        if not causes and failing and not noisy and unfinished:
            bullets.append("Not enough has been tested yet to name the cause.%s"
                           % (" Continue the run to get one: the command is printed at the"
                              " end." if meta.get("stopped") else ""))
        elif not causes and failing and not noisy:
            bullets.append("The failure is real but matches none of the expected patterns."
                           " The tables below show exactly which sequences light it.")
        if not failing and plain["n"] and v_idle != "SUPPORTED":
            bullets.append("The failure did not show up under lab conditions. What the lab did"
                           " not recreate is listed under 'Not reproduced' below.")
        if polluted:
            pass
        elif noisy or (control["n"] >= 2 and control["grade"] == "FAIL"
                       and v_timing != "SUPPORTED"):
            pass
        elif best_plain and plain["grade"] != "PASS":
            bullets.append("What works (%s came on): %s%s." % (
                _frac(best_plain), RECIPES[best_plain["recipe"]].text.split(" (")[0],
                _gap_text(best_plain["gap"])))
        elif plain["n"] and plain["grade"] != "PASS":
            bullets.append("No turn-on sequence tested works reliably.")

    # --- what to change ---------------------------------------------------------------------
    fix = []
    auto = tally(sel("auto_bounce"))
    auto_bright = tally(sel("auto_bounce_bright"))
    hopeless = noisy or (control["n"] >= 2 and control["grade"] == "FAIL" and not polluted
                         and v_timing != "SUPPORTED")
    if noisy and v_ext == "SUPPORTED":
        fix.append("Nothing to change yet. First stop whatever else is switching the lights:"
                   " disable the Trimlight integration in Home Assistant (Settings > Devices &"
                   " services > Trimlight > three-dot menu > Disable), close the Trimlight app,"
                   " and switch off any schedule in the app. Then run this again.")
        best_plain = best_bright = None
    elif hopeless:
        fix.append("No change to the integration or the automation fixes this: the commands"
                   " reach Trimlight's cloud (it answers success) and then do not take effect"
                   " on the controller. Check that the Trimlight app itself can switch the"
                   " lights on, power-cycle the controller, check its Wi-Fi signal, and take"
                   " this report to Trimlight support.")
        best_plain = best_bright = None
    elif polluted:
        fix.append("Integration: do not read the controller's state right after sending it a"
                   " command. Skip the 30 s poll (list, notify, detail) for at least a minute"
                   " after every command.")
        best_plain = best_bright = None
    elif v_idle == "SUPPORTED":
        fix.append("No ordering of commands fixes a controller that drops the first command"
                   " after a long time off. %s" % (
                       "Sending the turn-on a second time does: have the integration (or the"
                       " automation) repeat it after a minute." if retry["n"]
                       and retry["grade"] == "PASS" else
                       "A second try straight after did not help either (%s came on)."
                       % _frac(retry) if retry["n"] else ""))
    if mid_text and not polluted and not hopeless:
        fix.append("Integration: keep the status poll out of a turn-on. %s" % mid_text)
    if best_plain and plain["grade"] != "PASS" \
            and (best_plain["recipe"], best_plain["gap"]) != ("on_view_same", SPACING):
        fix.append("Integration, plain turn-on from off: %s%s. (%s came on.)" % (
            FIX_PLAIN[best_plain["recipe"]], _gap_text(best_plain["gap"]), _frac(best_plain)))
    if best_bright and bright["grade"] != "PASS" \
            and (best_bright["recipe"], best_bright["gap"]) != ("on_save_view", SPACING):
        fix.append("Integration, turn-on with a brightness: %s%s. (%s came on, brightness applied.)"
                   % (FIX_BRIGHT[best_bright["recipe"]], _gap_text(best_bright["gap"]),
                      _frac(best_bright)))
    elif not best_bright and not polluted and not hopeless and not unfinished \
            and bright["n"] and bright["grade"] != "PASS":
        fix.append("Integration, turn-on with a brightness: no sequence tested both brought the lights on"
                   " and applied the brightness every time; see the table.")
    failing_now = plain["grade"] != "PASS" or bright["grade"] not in ("PASS", "none")
    if failing_now and not polluted and not hopeless:
        if auto_bright["n"] >= 2 and auto_bright["grade"] == "PASS" and auto["grade"] in (
                "PASS", "none"):
            fix.append("Until the integration is changed, do it in the automation, as two"
                       " steps: turn the light on with a different effect; wait 5 seconds;"
                       " turn it on with the effect and brightness you want. Sent exactly"
                       " like that, %s came on%s."
                       % (_frac(auto_bright),
                          " (%s without a brightness)" % _frac(auto) if auto["n"] else ""))
        elif auto["n"] >= 2 and auto["grade"] == "PASS":
            fix.append("Until the integration is changed, do it in the automation, as two"
                       " steps: turn the light on with a different effect; wait 5 seconds;"
                       " turn it on with the effect you want, without a brightness. Sent"
                       " exactly like that, %s came on. With a brightness on the second step"
                       " only %s did." % (_frac(auto), _frac(auto_bright)))
        elif auto["n"] >= 2:
            fix.append("The two-step automation workaround (a different effect, wait 5 s, then"
                       " the wanted effect) does not work reliably either: %s came on, %s with"
                       " a brightness." % (_frac(auto), _frac(auto_bright)))

    # --- tables ---------------------------------------------------------------------------------
    def cell(ts):
        g = tally(ts)
        eyes_dark = sum(1 for t in ts if t["out"].get("human_late") is False
                        and t["out"]["on_final"])
        text = "%d/%d" % (g["k"], g["n"]) if g["n"] else "?"
        if g["unknown"]:
            text += " (+%d unsure)" % g["unknown"]
        if eyes_dark:
            text += " (!)"
        return text

    names = []
    for role in ROLE_ORDER + tuple(sorted(r for r in roles if r.startswith("E"))):
        name = (roles.get(role) or {}).get("name")
        if name and name not in names:
            names.append(name)
    matrix, while_rows = [], []
    seen_variants = []
    for t in pool:
        variant = (t["recipe"], t["gap"], bool(t["quiet"]))
        if t["stage"] in SIDE_STAGES or t["dwell"] > 60 or t["poll"]:
            continue
        if variant not in seen_variants:
            seen_variants.append(variant)
    order = list(RECIPES)
    for recipe, gap, quiet in sorted(seen_variants,
                                     key=lambda v: (order.index(v[0]), v[1], v[2])):
        row = {"recipe": recipe, "gap": gap, "quiet": quiet, "cells": {},
               "all": cell(sel(recipe, gap, quiet=quiet))}
        for name in names:
            ts = sel(recipe, gap, quiet=quiet, names={name})
            if ts:
                row["cells"][name] = cell(ts)
        (matrix if RECIPES[recipe].start == "off" else while_rows).append(row)

    # How failures looked over time, per recipe.
    timelines = {}
    for recipe in ("on_view_same", "on_save_view", "on_only", "on_view_other", "on_bounce"):
        ts = [t for t in sel(recipe) if not t["out"]["on_final"]]
        if ts:
            flashed = [t["out"]["last_on"] for t in ts if t["out"]["ever_on"]]
            timelines[recipe] = {
                "failed": len(ts), "never_on": len(ts) - len(flashed),
                "on_until": sorted(flashed)[len(flashed) // 2] if flashed else None}

    errors = {}
    for t in trials:
        for step in t.get("steps") or []:
            if not step.get("ok", True):
                key = "%s: %s" % (step["op"], step.get("err"))
                errors[key] = errors.get(key, 0) + 1

    soak = [t for t in usable if t["stage"] == "soak"]
    return {
        "meta": meta, "grades": grades, "verdicts": verdicts, "bullets": bullets, "fix": fix,
        "best": {"plain": (best_plain["recipe"], best_plain["gap"]) if best_plain else None,
                 "bright": (best_bright["recipe"], best_bright["gap"]) if best_bright else None,
                 "plain_rows": plain_rows, "bright_rows": bright_rows},
        "counts": {"trials": len(trials), "usable": len(usable), "confirmed": len(confirmed),
                   "loose": loose, "repeated": len(repeated), "disagree": disagree,
                   "noisy": noisy, "watched": sum(1 for t in usable
                                                  if t["out"].get("human_late") is not None)},
        "concord": concord, "dep": dep, "names": names, "matrix": matrix, "while": while_rows,
        "idle": idle_rows, "retry": retry, "timelines": timelines, "errors": errors,
        "rewrite_useful": rewrite_useful,
        "cold": [{"effect": t["effect"], "lit": came_on(t), "on_final": t["out"]["on_final"],
                  "pattern": t["out"].get("pattern")} for t in cold],
        "soak": [{"recipe": t["recipe"], "minutes": int(t["samples"][-1]["t"] // 60),
                  "pattern": t["out"].get("pattern"), "on_final": t["out"]["on_final"],
                  "off_from": t["out"].get("off_from")} for t in soak if t["samples"]],
    }


# --------------------------------------------------------------------------- #
# The report                                                                   #
# --------------------------------------------------------------------------- #


def _md(text):
    return str(text).replace("|", "/")


def _recipe_cell(row):
    text = RECIPES[row["recipe"]].text
    if row["gap"] != SPACING and len(RECIPES[row["recipe"]].steps) > 1:
        text += " [%g s between commands]" % row["gap"]
    if row["quiet"]:
        text += " [not read back for %d s]" % OBS_QUIET[0]
    return "`%s` %s" % (row["recipe"], _md(text))


def write_report(run_dir, result):
    meta = result["meta"]
    counts = result["counts"]
    device = meta.get("device") or {}
    cal = meta.get("calib") or {}
    lines = []
    add = lines.append

    add("# Trimlight turn-on lab: report")
    add("")
    add("Controller **%s** (id %s), firmware %s. Run depth: %s. Started %s, %s of testing,"
        " %d trials (%d usable), %d API calls. Script version %s." % (
            _md(device.get("name")), device.get("id"), device.get("fw") or "unknown",
            meta.get("depth"), meta.get("started"), fmt_dur(meta.get("elapsed") or 0),
            counts["trials"], counts["usable"], meta.get("calls") or 0, meta.get("version")))
    if meta.get("simulated"):
        add("")
        add("**SIMULATED controller (model `%s`). No real controller was involved.**"
            % meta["simulated"])
    if meta.get("stopped"):
        add("")
        add("**Stopped early: %s** Everything below covers what ran until then."
            % meta["stopped"])
    add("")
    add("## Bottom line")
    add("")
    for bullet in result["bullets"] or ["Nothing to report yet."]:
        add("- " + bullet)
    add("")
    add("## What to change")
    add("")
    for item in result["fix"] or ["Nothing: Home Assistant's own command sequences worked."
                                  if result["grades"]["ha_plain"]["grade"] == "PASS"
                                  else "Nothing to recommend yet."]:
        add("- " + item)
    add("")
    add("## Hypotheses")
    add("")
    add("| Hypothesis | Verdict | Evidence |")
    add("|---|---|---|")
    for v in result["verdicts"]:
        add("| %s | **%s** | %s |" % (_md(v["title"]), v["verdict"], _md(v["why"])))
    add("")

    names = result["names"]
    add("## Turning on from off")
    add("")
    add("Each cell is: times the lights ended up on / trials. Before every trial the"
        " controller was brought on showing that column's effect, then switched off for"
        " 25 s. `(!)` marks a case where the controller reported on but you saw it dark.")
    add("")
    add("| Commands sent | All | %s |" % " | ".join(_md(n) for n in names))
    add("|---|---|%s" % ("---|" * len(names)))
    for row in result["matrix"]:
        add("| %s | %s | %s |" % (_recipe_cell(row), row["all"],
                                  " | ".join(row["cells"].get(n, "") for n in names)))
    add("")
    add("## Lights already on")
    add("")
    add("Each cell is: times the lights were still on afterwards / trials.")
    add("")
    add("| Commands sent | All | %s |" % " | ".join(_md(n) for n in names))
    add("|---|---|%s" % ("---|" * len(names)))
    for row in result["while"]:
        add("| %s | %s | %s |" % (_recipe_cell(row), row["all"],
                                  " | ".join(row["cells"].get(n, "") for n in names)))
    add("")

    add("## After a long time off")
    add("")
    for row in result["cold"]:
        seen = "lit" if row["lit"] else "dark" if row["lit"] is False else (
            "reported on" if row["on_final"] else "reported off")
        add("- Cold start (the controller had been off since before the run; power on, then"
            " select '%s'): **%s** (reports over time: `%s`)."
            % (_md(row["effect"]), seen, row["pattern"]))
    for row in sorted(result["idle"], key=lambda r: r["minutes"]):
        seen = {True: "lit", False: "dark"}.get(row["lit"]) or (
            "reported on" if row["reported"] else "reported off")
        add("- %d min off%s, then `%s`: **%s** (the same commands shortly after use: %s)." % (
            row["minutes"], ", with no polling at all" if row["silent"] else
            ", polled every 30 s", recipe_label(row["recipe"], row["gap"]), seen,
            row["warm"].lower()))
    if result["retry"]["n"]:
        add("- After a failure, the same commands sent again straight away: %d of %d came on."
            % (result["retry"]["k"], result["retry"]["n"]))
    if not result["cold"] and not result["idle"]:
        add("- Not tested yet.")
    add("")
    add("## Staying on")
    add("")
    for row in result["soak"]:
        # A poll made the way Home Assistant makes it reads the report before
        # this one, so the first poll after a turn-on can still say "off".
        pattern = row["pattern"] or ""
        if row["off_from"] is not None:
            seen = "reported off from +%s s" % row["off_from"]
        elif "1" not in pattern:
            seen = "never reported on"
        elif pattern.startswith("1"):
            seen = "stayed on throughout"
        else:
            seen = "stayed on throughout (the first %s after the turn-on still said off: a" \
                   " poll made this way reads the report before the newest)" % (
                       "poll" if pattern.index("1") == 1 else "%d polls" % pattern.index("1"))
        add("- Turned on with `%s`, then polled every 30 s the way Home Assistant does for"
            " %d min: **%s**." % (row["recipe"], row["minutes"], seen))
    if not result["soak"]:
        add("- Not tested yet.")
    add("")

    if result["timelines"]:
        add("## How the failures looked")
        add("")
        for recipe, info in result["timelines"].items():
            text = "- `%s`: %d failures; %d never reported on" % (
                recipe, info["failed"], info["never_on"])
            if info["on_until"] is not None:
                text += ", the rest reported on until about +%d s and then off" % info["on_until"]
            add(text + ".")
        add("")

    concord = result["concord"]
    add("## The controller's reports against what you saw")
    add("")
    add("| | You saw lit | You saw dark |")
    add("|---|---|---|")
    add("| Reported on | %d | %d |" % (concord["on_lit"], concord["on_dark"]))
    add("| Reported off | %d | %d |" % (concord["off_lit"], concord["off_dark"]))
    add("")
    lag = ["%s after %s s" % (label, cal[key]) if cal.get(key) is not None
           else "%s: never seen" % label
           for label, key in (("on", "on_lag"), ("effect change", "view_lag"),
                              ("off", "off_lag")) if key in cal]
    if lag:
        add("How long a change took to show up in the reports: %s. The controller %s which"
            " effect it is showing%s." % (
                ", ".join(lag), "reports" if cal.get("identify") else "does not usably report",
                " (matched by %s)" % cal["identify_how"] if cal.get("identify_how") else ""))
        add("")

    add("## Saved effects")
    add("")
    by_name = {info.get("name"): role for role, info in (meta.get("roles") or {}).items()
               if role != "CUR"}
    kinds = {"F": "under investigation", "H": "Home Assistant's colour slot",
             "A": "yours, only ever selected", "A2": "yours, only ever selected",
             "T": "lab copy of '%s', API-created" % meta.get("twin_of"),
             "C": "lab solid colour, API-created", "X": "lab solid colour, saved as category 2"}
    add("| Effect | Role in this run | Category reported | Shape | Mode | Speed | Brightness |"
        " Pixel entries (lit) | Power on + select it | Power on only |")
    add("|---|---|---|---|---|---|---|---|---|---|")
    dep = result["dep"]
    for effect in meta.get("effects") or []:
        role = by_name.get(effect["name"])
        cells = []
        for recipe in ("on_view_same", "on_only"):
            g = dep[recipe]["per"].get(effect["name"])
            cells.append("%d/%d" % (g["k"], g["n"]) if g and g["n"] else "")
        add("| %s | %s | %s | %s | %s | %s | %s | %s (%s) | %s | %s |" % (
            _md(effect["name"]), kinds.get(role, "surveyed" if role else ""), effect["category"],
            effect["shape"], effect["mode"], effect["speed"], effect["brightness"],
            effect["entries"], effect["lit_entries"], cells[0], cells[1]))
    add("")
    created = cal.get("created") or {}
    if created:
        add("Lab effects: %s." % "; ".join("%s: %s" % (k, v) for k, v in created.items()))
        add("")

    add("## The controller's own schedule")
    add("")
    for label, key in (("Daily timers", "daily"), ("Calendar entries", "calendar")):
        entries = meta.get(key)
        if isinstance(entries, list) and entries:
            add("- %s: %d. `%s`" % (label, len(entries), jdump(entries)[:700]))
        else:
            add("- %s: none reported." % label)
    add("")

    add("## Oddities")
    add("")
    odd = False
    for text, count in sorted(result["errors"].items()):
        odd = True
        add("- API error during a trial, %d times: %s" % (count, _md(text)))
    anomalies = meta.get("anomalies") or []
    for kind in sorted({a["kind"] for a in anomalies}):
        same = [a for a in anomalies if a["kind"] == kind]
        odd = True
        add("- `%s`: %d times (first at %s)." % (kind, len(same), same[0].get("at")))
    if meta.get("unparseable"):
        odd = True
        add("- The cloud could not parse the controller's data (error 12006) %d times."
            % meta["unparseable"])
    if counts["usable"] != counts["confirmed"]:
        odd = True
        add("- In %d of %d trials the starting state could not be confirmed%s." % (
            counts["usable"] - counts["confirmed"], counts["usable"],
            "; they are counted anyway" if counts["loose"] else "; they are left out above"))
    for note in meta.get("notes") or []:
        odd = True
        add("- " + _md(note))
    if not odd:
        add("- None.")
    add("")

    grades = result["grades"]
    if grades["ha_plain"]["grade"] == "PASS" and grades["ha_bright"]["grade"] in ("PASS", "none"):
        add("## Not reproduced: what the lab did not recreate")
        add("")
        add("- More time off than tested here. The automation fires after about 18 hours off.")
        add("- A Home Assistant poll landing at an arbitrary moment during the turn-on.")
        add("- The time of day, and anything else that acts on the controller then (another"
            " automation, the Trimlight app's own timers).")
        add("- Whatever effect was last showing on the nights it failed, if it is not one of"
            " those tested above.")
        add("")

    left = meta.get("left")
    if left:
        add("## How the controller was left")
        add("")
        if left.get("switch") is None:
            add("- The controller could not be read at the end, so nothing was put back.")
        else:
            add("- Switch state %s, last effect '%s'."
                % (left.get("switch"), _md(left.get("effect"))))
        for name in left.get("lab_effects_left") or []:
            add("- Lab effect **not deleted**: %s. Delete it in the Trimlight app, or run the"
                " script with `--cleanup`." % name)
        for name in left.get("brightness_not_restored") or []:
            add("- Brightness **not restored** for: %s." % _md(name))
        if meta.get("rewrote"):
            add("- '%s' was re-saved through the API, unchanged, for the last experiment. If it"
                " no longer comes back by itself after a power-on, open it in the Trimlight app"
                " and save it there again." % _md(meta["rewrote"]))
        add("")
    add("## Files")
    add("")
    add("`trials.jsonl` has every trial (commands, timings, each read-back); `events.jsonl`"
        " every API call and its answer; `snapshot_before.json` the controller as it was"
        " found. No credentials are in any of them, and the device id is left out.")
    add("")

    try:
        with open(os.path.join(run_dir, "report.md"), "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines))
        with open(os.path.join(run_dir, "verdicts.json"), "w", encoding="utf-8") as handle:
            json.dump({
                "grades": grades, "best": result["best"], "counts": counts,
                "concord": concord,
                "verdicts": {v["id"]: v["verdict"] for v in result["verdicts"]},
            }, handle, indent=1, sort_keys=True)
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# Simulated controllers, for checking this script against known faults         #
# --------------------------------------------------------------------------- #

SIM_DEFAULTS = dict(
    on_restores="always",  # after power-on the last effect comes back: always/never/app_only
    dark_reverts=20.0,  # a power-on that showed nothing falls back to off after this long
    view_same="ok",  # selecting the effect it already holds: ok / ignore / toggle
    drop_after_on=0.0,  # effect commands this soon after power-on are lost
    idle_drop=None,  # off for longer than this: the next command is lost
    flaky=0.0,  # chance that any command is lost
    lag=1.0,  # seconds before a change shows up in what the cloud reports
    observer=0.0,  # a status request this soon after power-on switches it back off
    save_kills=0.0,  # a save this soon after power-on switches it back off
    dead=False,  # no command does anything
    meddle=None,  # something else flips the switch this often (seconds)
    has_id=True,  # currentEffect carries the effect's id
    polled_off=False,  # asked for its state while off, it takes commands as one was measured to
    list_lag=0.0,  # seconds before a save or a delete shows in the effect list (twice that when off)
)
SIM_MODELS = {
    "healthy": {},
    "toggle": {"view_same": "toggle"},
    "toggle_no_id": {"view_same": "toggle", "has_id": False},
    "ignore": {"on_restores": "never", "view_same": "ignore"},
    "ignore_reports_on": {"on_restores": "never", "view_same": "ignore", "dark_reverts": None},
    "ignore_slow_reports": {"on_restores": "never", "view_same": "ignore", "lag": 12.0},
    "api_effects": {"on_restores": "app_only", "view_same": "ignore"},
    "timing": {"on_restores": "never", "drop_after_on": 2.0},
    "idle": {"idle_drop": 600.0},
    "flaky": {"flaky": 0.35},
    "observer": {"observer": 10.0},
    "save_kills": {"save_kills": 10.0},
    "dead": {"dead": True},
    "meddler": {"meddle": 437.0},
    # What a real controller (firmware 1.17.75) did over eight hours of trials.
    "measured": {"polled_off": True, "list_lag": 5.0},
}


def _sim_effect(effect_id, name, colors, by, mode=1, speed=100, brightness=255):
    pixels = [{"index": i, "count": 3 if i < len(colors) else 0,
               "color": colors[i] if i < len(colors) else 0, "disable": False}
              for i in range(MAX_PIXEL_ENTRIES)]
    return {"id": effect_id, "name": name, "category": 2 if by == "app" else 1, "mode": mode,
            "speed": speed, "brightness": brightness, "pixels": pixels, "_by": by}


class SimController:
    """A controller behind a cloud, with one planted quirk."""

    def __init__(self, clock, model, seed=1):
        self.clock = clock
        self.m = dict(SIM_DEFAULTS, **SIM_MODELS[model])
        self.rng = random.Random(seed)  # noqa: S311
        self.effects = [
            _sim_effect(1, "NEW YEAR", [0xFFD700, 0xFFFFFF, 0xC0C0C0], "api", brightness=230),
            _sim_effect(2, "INDEPENDENCE DAY", [0xFF0000, 0xFFFFFF, 0x0000FF], "app"),
            _sim_effect(3, "CHRISTMAS", [0xFF0000, 0x00FF00], "app", mode=2),
            _sim_effect(4, "HALLOWEEN", [0xFF6600, 0x800080], "app", speed=80),
            _sim_effect(5, "EASTER", [0xFFB6C1, 0x87CEEB, 0xFFFACD], "app", mode=3),
            dict(_sim_effect(6, HA_COLOR_NAME, [], "api", mode=0, speed=127, brightness=180),
                 pixels=solid_pixels(0xFF8800)),
        ]
        self.next_id = 20
        self.switch = 0
        self.lit = False
        self.current = copy.deepcopy(self.effects[0])
        self.on_at = None
        self.last_cmd = clock.now() - 18 * 3600
        self.timers = []
        self.deaf_until = 0.0
        self.next_meddle = clock.now() + 220.0
        self.history = [(clock.now() - 18 * 3600, 0, copy.deepcopy(self.current))]
        # The measured controller: when it was last asked for its state while
        # off, whether it has let one command go by since, and the reports it
        # made when asked, each with the moment the cloud has it.
        self.asked = None
        self.swallowed = False
        self.reports = [(float("-inf"), 0, copy.deepcopy(self.current))]
        # What the cloud lists as saved, which can run behind the controller.
        self.listing = [(float("-inf"), [self._public(e) for e in self.effects])]
        # Commands to let go by unanswered, by kind: for testing the clean-up.
        self.drop = {}

    # -- state changes ---------------------------------------------------- #

    def _log(self):
        self.history.append((self.clock.now(), self.switch, copy.deepcopy(self.current)))

    def _off(self):
        self.switch, self.lit, self.on_at = 0, False, None
        self.asked, self.swallowed = None, False
        self._log()

    def _on(self):
        if self.switch:
            return
        self.switch, self.on_at = 1, self.clock.now()
        restores = self.m["on_restores"] == "always" or (
            self.m["on_restores"] == "app_only" and self.current.get("_by") == "app")
        self.lit = self.lit or restores
        if not self.lit and self.m["dark_reverts"] is not None:
            self.timers.append(self.clock.now() + self.m["dark_reverts"])
        self._log()

    def _show(self, effect):
        self.current, self.lit = effect, True
        self._log()

    def _tick(self):
        now = self.clock.now()
        while self.m["meddle"] and self.next_meddle <= now:
            # Another hand on the switch: a schedule, an automation, the app.
            at = self.next_meddle
            self.next_meddle += self.m["meddle"]
            if self.switch:
                self.switch, self.lit, self.on_at = 0, False, None
            else:
                self.switch, self.lit, self.on_at = 1, True, at
            self.history.append((at, self.switch, copy.deepcopy(self.current)))
        for due in [t for t in self.timers if t <= now]:
            self.timers.remove(due)
            if self.switch and not self.lit:
                self.switch, self.on_at = 0, None
                self.history.append((due, 0, copy.deepcopy(self.current)))

    def _lost(self, kind):
        m, now = self.m, self.clock.now()
        idle = now - self.last_cmd
        self.last_cmd = now
        if self.drop.get(kind, 0) > 0:
            self.drop[kind] -= 1
            return True
        if m["polled_off"]:
            return self._polled_off_loses(now)
        if m["dead"] or now < self.deaf_until or (
                m["flaky"] and self.rng.random() < m["flaky"]):
            return True
        if m["idle_drop"] and not self.switch and idle > m["idle_drop"]:
            return True
        return (kind != "switch" and m["drop_after_on"] and self.on_at is not None
                and now - self.on_at < m["drop_after_on"])

    def _polled_off_loses(self, now):
        """What becomes of a command on the measured controller.

        On, or off and not asked for its state since it went off, it acts on
        everything at once. Asked while off, it loses what it is sent for 5 s,
        lets the next command go by, acts on the one after that, and then
        takes no other for 5 s.
        """
        if now < self.deaf_until:
            return True
        if self.switch or self.asked is None:
            return False
        if now - self.asked < 5.0:
            return True
        if not self.swallowed:
            self.swallowed = True
            return True
        self.asked, self.swallowed = None, False
        self.deaf_until = now + 5.0
        return False

    def _relist(self, lag=True):
        """Note the effect list as the cloud will show it once it catches up."""
        delay = self.m["list_lag"] * (1 if self.switch else 2) if lag else 0.0
        self.listing.append((self.clock.now() + delay, [self._public(e) for e in self.effects]))

    def _listed(self):
        now = self.clock.now()
        shown = [entry for entry in self.listing if entry[0] <= now]
        self.listing = shown[-1:] + [entry for entry in self.listing if entry[0] > now]
        return [dict(effect) for effect in shown[-1][1]]

    def _reported(self):
        if self.m["polled_off"]:
            # The cloud holds the report made at the last request for one,
            # from a second after that request.
            now = self.clock.now()
            ready = [entry for entry in self.reports if entry[0] <= now]
            self.reports = ready[-1:] + [entry for entry in self.reports if entry[0] > now]
            return ready[-1][1], ready[-1][2]
        cutoff = self.clock.now() - self.m["lag"]
        entry = self.history[0]
        for item in self.history:
            if item[0] <= cutoff:
                entry = item
        return entry[1], entry[2]

    @staticmethod
    def _public(effect, with_id=True):
        return {k: v for k, v in effect.items()
                if not k.startswith("_") and (with_id or k != "id")}

    def _find(self, effect_id):
        return next((e for e in self.effects if e["id"] == effect_id), None)

    # -- the API ---------------------------------------------------------- #

    def handle(self, path, body):
        self._tick()
        payload = body.get("payload") or {}
        if path.endswith("/devices"):
            return 0, None, {"total": 1, "current": 0, "data": [{
                "deviceId": "SIMULATED-0001", "name": "Simulated house",
                "switchState": self._reported()[0], "connectivity": 1, "state": 0,
                "fwVersionName": "sim"}]}
        if path.endswith("/notify-update-shadow"):
            if self.m["observer"] and self.on_at is not None \
                    and self.clock.now() - self.on_at < self.m["observer"]:
                self._off()
            if self.m["polled_off"]:
                now = self.clock.now()
                if not self.switch:
                    # Whatever it had let go by, it starts over.
                    self.asked, self.swallowed = now, False
                # Brought on less than 8 s ago, it still reports itself off.
                on = bool(self.switch) and (self.on_at is None or now - self.on_at >= 8.0)
                self.reports.append((now + 1.0, 1 if on else 0, dict(self.current)))
            return 0, None, None
        if path.endswith("/device/get"):
            switch, current = self._reported()
            return 0, None, {
                "name": "Simulated house", "switchState": switch, "connectivity": 1,
                "currentEffect": self._public(current, self.m["has_id"]),
                "effects": self._listed(), "daily": [], "calendar": []}
        if path.endswith("/device/update"):
            if not self._lost("switch"):
                self._on() if payload.get("switchState") else self._off()
            return 0, None, None
        if path.endswith("/effect/view"):
            effect = self._find(payload.get("id"))
            if effect is None:
                return 12005, "The effect does not exist", None
            if self._lost("view"):
                return 0, None, None
            same = self.current.get("id") == effect["id"]
            if same and self.m["view_same"] == "ignore":
                return 0, None, None
            if same and self.m["view_same"] == "toggle" and self.lit:
                self._off()
                return 0, None, None
            if self.m["polled_off"] and not self.switch:
                # The effect command is what brings the measured one on.
                self.switch, self.on_at = 1, self.clock.now()
            self._show(copy.deepcopy(effect))
            return 0, None, None
        if path.endswith("/effect/save"):
            if payload.get("category") not in (0, 1):
                return 12008, "Valid values: 0 (built-in effect), 1 (custom effect)", None
            fields = {k: copy.deepcopy(v) for k, v in payload.items() if k != "id"}
            if payload.get("id") in (-1, None):
                effect = dict(fields, id=self.next_id, _by="api")
                self.next_id += 1
                self.effects.append(effect)
                self._relist(lag=False)  # a new effect is listed at once
                return 0, None, {"id": effect["id"]}
            effect = self._find(payload["id"])
            if effect is None:
                return 12005, "The effect does not exist", None
            if (self.m["polled_off"] or self.drop) and self._lost("save"):
                return 0, None, {"id": effect["id"]}  # answered all the same
            effect.update(fields, _by="api")
            self._relist()
            if self.current.get("id") == effect["id"]:
                self.current.update(copy.deepcopy(fields), _by="api")  # stored, not repainted
                self._log()
            if self.m["save_kills"] and self.on_at is not None and not self._lost("save") \
                    and self.clock.now() - self.on_at < self.m["save_kills"]:
                self._off()
                self.deaf_until = self.clock.now() + 5.0
            return 0, None, {"id": effect["id"]}
        if path.endswith("/effect/preview"):
            if self.m["polled_off"] and not self.switch:
                self._lost("preview")  # taken like any command, but it lights nothing
            elif not self._lost("preview"):
                self._show(dict(copy.deepcopy(payload), id=-1, _by="api"))
            return 0, None, None
        if path.endswith("/effect/delete"):
            if (self.m["polled_off"] or self.drop) and self._lost("delete"):
                return 0, None, None  # answered all the same
            self.effects = [e for e in self.effects if e["id"] != payload.get("id")]
            self._relist()
            return 0, None, None
        return 404, "unknown path", None


class SimTransport:
    def __init__(self, controller, clock, seed=1):
        self.controller = controller
        self.clock = clock
        self.rng = random.Random(seed + 7)  # noqa: S311
        self._last_end = -1e12

    def send(self, method, path, body, attempts=3, gap=SPACING):
        wait = self._last_end + gap - self.clock.now()
        if wait > 0:
            self.clock.sleep(wait)
        sent = self.clock.now()
        latency = 0.12 + self.rng.random() * 0.25
        self.clock.sleep(latency / 2)
        code, desc, payload = self.controller.handle(path, body)
        self.clock.sleep(latency / 2)
        self._last_end = self.clock.now()
        return Reply(ok=code == 0, code=code, desc=desc, payload=payload,
                     ms=int(latency * 1000), sent_at=sent, done_at=self._last_end, http=200)


class SimHuman:
    """Someone who watches the simulated lights and always answers truthfully."""

    interactive = True

    def __init__(self, controller):
        self.controller = controller
        self.gone = False

    def ask_lit(self, prompt):
        return bool(self.controller.lit)

    def confirm(self, prompt, default=False):
        return True

    def pause(self, prompt):
        return None

    def choose(self, prompt, options):
        return 0


def simulate(model, run_dir, depth="standard", watched=True, seed=1, rewrite=True):
    """A complete run against a simulated controller. Returns the analysis."""
    clock = VirtualClock()
    tz = timezone(timedelta(hours=-6))
    journal = Journal(run_dir, clock, tz)
    controller = SimController(clock, model, seed)
    cloud = Cloud(SimTransport(controller, clock, seed), clock, journal, tz)
    human = SimHuman(controller) if watched else NoHuman()
    opts = {"depth": depth, "seed": seed, "attended": watched, "rewrite_ok": rewrite,
            "simulate": model}
    lab = Lab(cloud, clock, journal, human, opts)
    lab.pick_device()
    lab.preflight()
    lab.estimate_plan()
    clock.sleep(20.0)  # a person reads the plan and presses Enter
    try:
        lab.run()
    except Abort as err:
        lab.state["stopped"] = str(err)
    lab.cleanup()
    result = lab.checkpoint(final=True)
    result["_controller"] = controller
    result["_lab"] = lab
    return result


# What each planted fault must be diagnosed as. A wrong verdict here means the
# analysis cannot be trusted on a real controller either.
SELFTEST = {
    "healthy": {"ha_plain": "PASS", "ha_bright": "PASS", "control": "PASS",
                "same_effect_trigger": "REFUTED", "idle": "REFUTED", "polling": "REFUTED",
                "interference": "REFUTED", "reports_match_lights": "PARTLY",
                "best": ("on_only", SPACING)},
    "toggle": {"ha_plain": "FAIL", "ha_bright": "FAIL", "control": "PASS",
               "same_effect_trigger": "SUPPORTED", "reselect_turns_off": "SUPPORTED",
               "power_on_dark_reselect_ignored": "REFUTED", "effect_dependent": "REFUTED",
               "timing": "REFUTED", "polling": "REFUTED", "power_on_restores": "YES",
               "best": ("on_only", SPACING), "best_bright": ("save_on", SPACING)},
    "toggle_no_id": {"ha_plain": "FAIL", "reselect_turns_off": "SUPPORTED",
                     "best": ("on_only", SPACING)},
    "ignore": {"ha_plain": "FAIL", "ha_bright": "FAIL", "control": "PASS",
               "same_effect_trigger": "SUPPORTED", "reselect_turns_off": "REFUTED",
               "power_on_dark_reselect_ignored": "SUPPORTED", "effect_dependent": "REFUTED",
               "timing": "REFUTED", "power_on_restores": "NO", "save_disturbs": "REFUTED",
               "best": ("on_bounce", SPACING), "best_bright": ("on_preview", SPACING)},
    "ignore_reports_on": {"ha_plain": "FAIL", "reports_match_lights": "NO",
                          "power_on_dark_reselect_ignored": "SUPPORTED",
                          "best": ("on_bounce", SPACING)},
    "ignore_slow_reports": {"ha_plain": "FAIL", "control": "PASS",
                            "power_on_dark_reselect_ignored": "SUPPORTED",
                            "best": ("on_bounce", SPACING)},
    "api_effects": {"ha_plain": "MIXED", "control": "PASS", "effect_dependent": "SUPPORTED",
                    "api_copy_differs": "SUPPORTED", "api_resave_breaks": "SUPPORTED",
                    "power_on_dark_reselect_ignored": "SUPPORTED",
                    "power_on_restores": "DEPENDS ON THE EFFECT",
                    "best": ("on_bounce", SPACING)},
    "timing": {"ha_plain": "FAIL", "timing": "SUPPORTED", "best": ("on_view_same", 5.0),
               "power_on_dark_reselect_ignored": "REFUTED", "power_on_restores": "NO",
               "best_bright": ("on_save_view", 5.0)},
    "idle": {"ha_plain": "PASS", "control": "PASS", "idle": "SUPPORTED", "retry": "PASS"},
    "flaky": {"noisy": True, "best": None, "best_bright": None, "timing": "UNCLEAR",
              "effect_dependent": "UNCLEAR", "idle": "UNCLEAR"},
    "observer": {"polling": "SUPPORTED", "timing": "UNCLEAR", "best": None},
    "save_kills": {"ha_plain": "PASS", "ha_bright": "FAIL", "save_disturbs": "SUPPORTED",
                   "best": ("on_only", SPACING), "best_bright": ("save_on", SPACING)},
    "dead": {"ha_plain": "FAIL", "control": "FAIL", "best": None, "interference": "UNCLEAR",
             "reselect_turns_off": "UNCLEAR"},
    "meddler": {"interference": "SUPPORTED", "noisy": True, "best": None, "best_bright": None},
    # The diagnosis the real controller's records lead to.
    "measured": {"ha_plain": "PASS", "ha_bright": "FAIL", "control": "PASS",
                 "polling": "SUPPORTED", "timing": "SUPPORTED", "save_disturbs": "SUPPORTED",
                 "same_effect_trigger": "REFUTED", "reselect_turns_off": "REFUTED",
                 "effect_dependent": "REFUTED", "idle": "REFUTED", "interference": "REFUTED",
                 "power_on_restores": "NO", "reports_match_lights": "YES",
                 "best": ("on_view_same", SPACING), "best_bright": ("on_save_view", 5.0)},
}

# The clean-up against a controller that answers success and lets commands go
# by: what it loses, and whether a lab effect may then be left behind.
SELFTEST_CLEANUP = (
    ("nothing lost", {}, False),
    ("deletes and a save lost", {"delete": 2, "save": 1}, False),
    ("every delete lost", {"delete": 99}, True),
)


def selftest_cleanup():
    """Check that the clean-up re-sends what was lost, and says what it left."""
    import tempfile

    failures = 0
    for title, drop, expect_left in SELFTEST_CLEANUP:
        run_dir = tempfile.mkdtemp(prefix="trimlight-selftest-")
        OUT.quiet = True
        wrong = {}
        try:
            clock = VirtualClock()
            tz = timezone(timedelta(hours=-6))
            journal = Journal(run_dir, clock, tz)
            controller = SimController(clock, "measured")
            cloud = Cloud(SimTransport(controller, clock), clock, journal, tz)
            lab = Lab(cloud, clock, journal, NoHuman(),
                      {"depth": "quick", "seed": 1, "attended": False, "rewrite_ok": False})
            lab.pick_device()
            lab.preflight()
            lab.create_lab_effects()
            # A brightness a trial changed, on a controller left the way the
            # first long run was: off, and asked for its state moments ago.
            first = controller.effects[0]
            lab.state["restore"][str(first["id"])] = {
                "name": first["name"], "brightness": first["brightness"]}
            first["brightness"] = BRIGHT_B
            controller._relist(lag=False)
            lab.read()
            controller.drop = dict(drop)
            lab.cleanup()
            left = lab.state["left"]
            there = sorted(e["name"] for e in controller.effects if e["name"] in LAB_NAMES)
            if sorted(left["lab_effects_left"]) != there:
                wrong["said to be left"] = (there, left["lab_effects_left"])
            if bool(there) != expect_left:
                wrong["lab effects left"] = (expect_left, there)
            if first["brightness"] != 230 or left["brightness_not_restored"]:
                wrong["brightness"] = (230, first["brightness"])
            if controller.switch != 0 or left["switch"] != 0:
                wrong["switch"] = (0, controller.switch)
        finally:
            shutil.rmtree(run_dir, ignore_errors=True)
            OUT.quiet = False
        say("%-31s %s" % ("clean-up, " + title, "ok" if not wrong else "WRONG: %s" % wrong))
        failures += bool(wrong)
    return failures


def selftest_found_on():
    """Check that a controller found on is left on when a run stops early.

    Stopped before anything was created or changed, with the lights switched
    off by the opening checks: there is nothing to put back but the switch.
    """
    import tempfile

    run_dir = tempfile.mkdtemp(prefix="trimlight-selftest-")
    OUT.quiet = True
    wrong = {}
    try:
        clock = VirtualClock()
        tz = timezone(timedelta(hours=-6))
        journal = Journal(run_dir, clock, tz)
        controller = SimController(clock, "measured")
        cloud = Cloud(SimTransport(controller, clock), clock, journal, tz)
        lab = Lab(cloud, clock, journal, NoHuman(),
                  {"depth": "quick", "seed": 1, "attended": False, "rewrite_ok": False})
        lab.pick_device()
        lab.preflight()
        lab.state["original"]["switch"] = SWITCH_MANUAL
        if controller.switch:
            cloud.switch(SWITCH_OFF)
            clock.sleep(30)
        lab.read()
        lab.cleanup()
        if controller.switch != 1 or lab.state["left"]["switch"] != 1:
            wrong["switch"] = (1, controller.switch, lab.state["left"]["switch"])
        if [e["name"] for e in controller.effects if e["name"] in LAB_NAMES]:
            wrong["lab effects"] = "created by the clean-up"
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)
        OUT.quiet = False
    say("%-31s %s" % ("clean-up, found on", "ok" if not wrong else "WRONG: %s" % wrong))
    return int(bool(wrong))


def selftest_records():
    """Check that a --cleanup call does not pass for part of the run it tidies."""
    import tempfile

    now = 1796666400.0
    tz = timezone(timedelta(hours=-6))

    def at(seconds_ago, **event):
        event["t"] = datetime.fromtimestamp(now - seconds_ago, tz).isoformat(
            timespec="milliseconds")
        return jdump(event)

    hour = 3600
    cases = (
        # title, the events on record, events of the run itself, ended long ago
        ("a run just over",
         [at(8 * hour, k="start", argv=[]), at(120, k="api")], 2, False),
        ("a run of yesterday",
         [at(30 * hour, k="start", argv=[]), at(22 * hour, k="api")], 2, True),
        ("tidied a minute ago",
         [at(30 * hour, k="start", argv=[]), at(22 * hour, k="api"),
          at(90, k="start", argv=["--cleanup", "run"]), at(60, k="api"), at(50, k="api")],
         2, True),
        ("tidied twice, said in short",
         [at(30 * hour, k="start", argv=["--quick"]), at(22 * hour, k="api"),
          at(900, k="start", argv=["--clean=run"]), at(880, k="api"),
          at(90, k="start", mode="cleanup", argv=[]), at(60, k="api")],
         2, True),
        ("resumed after a tidy",
         [at(30 * hour, k="start", argv=[]), at(22 * hour, k="api"),
          at(2 * hour, k="start", argv=["--cleanup", "run"]), at(2 * hour - 9, k="api"),
          at(600, k="start", mode="resume", argv=["--resume", "run"]), at(300, k="api"),
          "{torn"],
         4, False),
        ("another option that begins alike",
         [at(30 * hour, k="start", argv=["--client-id", "x"]), at(60, k="api")], 2, False),
    )
    failures = 0
    for title, lines, own, long_ago in cases:
        run_dir = tempfile.mkdtemp(prefix="trimlight-selftest-")
        wrong = {}
        try:
            with open(os.path.join(run_dir, "events.jsonl"), "w", encoding="utf-8") as handle:
                handle.write("\n".join(lines) + "\n")
            seen = len(list(run_events(run_dir)))
            if seen != own:
                wrong["events of the run"] = (own, seen)
            if ended_long_ago(run_dir, now) != long_ago:
                wrong["ended long ago"] = long_ago
        finally:
            shutil.rmtree(run_dir, ignore_errors=True)
        say("%-31s %s" % ("records, " + title, "ok" if not wrong else "WRONG: %s" % wrong))
        failures += bool(wrong)
    return failures


def selftest(keep=None):
    """Run every simulated fault and check the diagnosis. Returns failure count."""
    import tempfile

    failures = 0
    OUT.quiet = True
    for model, expected in SELFTEST.items():
        for watched in (True, False):
            if not watched and model == "ignore_reports_on":
                continue  # only eyes can catch a controller that reports on while dark
            run_dir = tempfile.mkdtemp(prefix="trimlight-selftest-")
            try:
                result = simulate(model, run_dir, watched=watched)
                got = {v["id"]: v["verdict"] for v in result["verdicts"]}
                got.update({k: g["grade"] for k, g in result["grades"].items()})
                got["retry"] = result["retry"]["grade"]
                got["noisy"] = result["counts"]["noisy"]
                got["best"] = result["best"]["plain"]
                got["best_bright"] = result["best"]["bright"]
                wrong = {k: (v, got.get(k)) for k, v in expected.items()
                         if got.get(k) != v and not (k == "reports_match_lights" and not watched)}
                if model not in ("flaky", "meddler") and got["noisy"]:
                    wrong["noisy"] = (False, True)
                crashed = [t["key"] for t in result["_lab"].trials if t.get("crash")]
                if crashed:
                    wrong["crashed trials"] = (0, crashed[:3])
                sim = result["_controller"]
                leftovers = [e["name"] for e in sim.effects if e["name"] in LAB_NAMES]
                if leftovers:
                    wrong["cleanup"] = ("no lab effects left", leftovers)
                if sim.effects[0]["brightness"] != 230 or sim.effects[5]["brightness"] != 180:
                    wrong["brightness"] = ("restored", "not restored")
                if sim.switch != 0 and model not in ("flaky", "meddler"):
                    wrong["left"] = ("off", "on")
            finally:
                if keep:
                    target = os.path.join(keep, "%s-%s" % (model, "watched" if watched else "blind"))
                    shutil.rmtree(target, ignore_errors=True)
                    shutil.move(run_dir, target)
                else:
                    shutil.rmtree(run_dir, ignore_errors=True)
            OUT.quiet = False
            say("%-22s %-8s %s" % (model, "watched" if watched else "blind",
                                   "ok" if not wrong else "WRONG: %s" % wrong))
            OUT.quiet = True
            failures += bool(wrong)
    OUT.quiet = False
    failures += selftest_cleanup()
    failures += selftest_found_on()
    failures += selftest_records()
    say("selftest: %s" % ("all diagnoses correct" if not failures else "%d wrong" % failures))
    return failures


# --------------------------------------------------------------------------- #
# Running it for real                                                          #
# --------------------------------------------------------------------------- #

HA_CONFIG_DIRS = ("/config", "/homeassistant", "~/config", "~/homeassistant",
                  "~/.homeassistant", "/usr/share/hassio/homeassistant")


def find_ha_config(explicit=None):
    """The Home Assistant config folder, when this runs on the HA machine."""
    for found in (explicit, os.environ.get("HASS_CONFIG"), *HA_CONFIG_DIRS):
        if found:
            path = os.path.expanduser(found)
            if os.path.isfile(os.path.join(path, ".storage", "core.config_entries")):
                return path
    return None


def _ha_storage(ha_dir, name):
    try:
        with open(os.path.join(ha_dir, ".storage", name), encoding="utf-8") as handle:
            return json.load(handle).get("data") or {}
    except (OSError, ValueError, AttributeError):
        return {}


def ha_credentials(ha_dir):
    """The Client ID and Secret the Trimlight integration is set up with."""
    for entry in _ha_storage(ha_dir, "core.config_entries").get("entries") or []:
        data = entry.get("data") or {}
        # "trimlight" is the domain the integration had before 2.0.0.
        if entry.get("domain") in ("trimlight_edge", "trimlight") \
                and data.get("client_id") and data.get("client_secret"):
            return str(data["client_id"]), str(data["client_secret"])
    return None


def resolve_tz(name, ha_dir):
    """The home's time zone: --tz, else Home Assistant's, else this computer's."""
    source = "--tz"
    if not name and ha_dir:
        name, source = _ha_storage(ha_dir, "core.config").get("time_zone"), "Home Assistant"
    if name:
        try:
            from zoneinfo import ZoneInfo

            return ZoneInfo(name), "%s (from %s)" % (name, source)
        except Exception:  # no zoneinfo module, or no zone data installed
            say("! This Python cannot load the time zone '%s'; using this computer's clock"
                " instead. If that clock is not your local time, stop and install tzdata."
                % name)
    local = datetime.now().astimezone().tzinfo
    return local, "this computer's local time (%s)" % datetime.now().astimezone().strftime("%Z %z")


def resolve_credentials(args, ha_dir, interactive):
    client_id = args.client_id or os.environ.get("TRIMLIGHT_CLIENT_ID")
    secret = args.client_secret or os.environ.get("TRIMLIGHT_CLIENT_SECRET")
    if client_id and secret:
        return client_id.strip(), secret.strip()
    if ha_dir:
        found = ha_credentials(ha_dir)
        if found:
            say("Using the Trimlight credentials stored by Home Assistant in %s." % ha_dir)
            return found
    if not interactive:
        raise Abort("No credentials. Set TRIMLIGHT_CLIENT_ID and TRIMLIGHT_CLIENT_SECRET, or"
                    " run this where it can ask for them.")
    say("Enter the Trimlight Client ID and Client Secret: the same two values you typed into"
        " the Home Assistant integration. They are used for this run only and not saved.")
    client_id = client_id or input("  Client ID: ")
    secret = secret or getpass.getpass("  Client Secret (hidden as you paste): ")
    if not client_id.strip() or not secret.strip():
        raise Abort("Both the Client ID and the Client Secret are needed.")
    return client_id.strip(), secret.strip()


def make_run_dir(explicit, clock_time):
    name = "trimlight-lab-" + clock_time.strftime("%Y%m%d-%H%M%S")
    import tempfile

    for base in (explicit, os.getcwd(), os.path.expanduser("~"), tempfile.gettempdir()):
        if not base:
            continue
        path = base if base == explicit else os.path.join(base, name)
        try:
            os.makedirs(path, exist_ok=True)
            with open(os.path.join(path, ".write-test"), "w") as handle:
                handle.write("")
            os.remove(os.path.join(path, ".write-test"))
            return os.path.abspath(path)
        except OSError:
            continue
    raise Abort("Could not create a folder for the results.")


def load_trials(run_dir):
    trials = []
    try:
        with open(os.path.join(run_dir, "trials.jsonl"), encoding="utf-8") as handle:
            for line in handle:
                try:
                    trials.append(json.loads(line))
                except ValueError:
                    continue  # a half-written last line from a crash
    except OSError:
        pass
    return trials


def only_tidied(event):
    """Whether a "start" event is that of a --cleanup call."""
    if "mode" in event:
        return event["mode"] == "cleanup"
    for arg in event.get("argv") or []:
        flag = str(arg).split("=", 1)[0]
        # argparse takes any unambiguous beginning of the option's name.
        if len(flag) > len("--cl") and "--cleanup".startswith(flag):
            return True
    return False


def run_events(run_dir):
    """The events of a run itself, oldest first.

    A --cleanup call on the folder writes to the same file, later, and is
    left out: it is no part of the run, and must not make the run look longer
    or more recent than it was.
    """
    tidying = False
    try:
        with open(os.path.join(run_dir, "events.jsonl"), encoding="utf-8") as handle:
            for line in handle:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("k") == "start":
                    tidying = only_tidied(event)
                if not tidying:
                    yield event
    except OSError:
        return


def ended_long_ago(run_dir, now=None):
    """Whether a run last did anything more than half an hour ago.

    By the run's own records. The time the file was last written will not
    do: every --cleanup call writes to it, so a second one, minutes after
    the first, would take the run for one that has only just ended.
    """
    last = None
    for event in run_events(run_dir):
        try:
            last = datetime.fromisoformat(event["t"]).timestamp()
        except (KeyError, TypeError, ValueError):
            continue
    if last is None:
        try:
            last = os.path.getmtime(os.path.join(run_dir, "events.jsonl"))
        except OSError:
            return True
    return (time.time() if now is None else now) - last > 30 * 60


def report_only(run_dir):
    """Write a run's report again from its records. Nothing is sent anywhere."""
    run_dir = os.path.abspath(run_dir)
    try:
        with open(os.path.join(run_dir, "state.json"), encoding="utf-8") as handle:
            state = json.load(handle)
    except (OSError, ValueError):
        raise Abort("%s has no state.json: it is not a run folder of this script."
                    % run_dir) from None
    trials = load_trials(run_dir)
    effects, calls, unparseable, last = [], 0, 0, None
    for event in run_events(run_dir):
        last = event.get("t") or last
        if event.get("k") == "api":
            calls += 1
            unparseable += event.get("code") == UNPARSEABLE_CODE
        elif event.get("k") == "effects" and isinstance(event.get("effects"), list):
            effects = event["effects"]
    snapshot = {}
    try:
        with open(os.path.join(run_dir, "snapshot_before.json"), encoding="utf-8") as handle:
            snapshot = json.load(handle)
    except (OSError, ValueError):
        pass
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    try:
        elapsed = (datetime.fromisoformat(last)
                   - datetime.fromisoformat(state["started"])).total_seconds()
    except (KeyError, TypeError, ValueError):
        elapsed = 0
    made_with = state.get("version")
    meta = {
        "version": VERSION if made_with == VERSION else
        "%s, reading the records of a run made with %s" % (VERSION, made_with),
        "device": state.get("device") or {}, "roles": state.get("roles") or {},
        "calib": state.get("calib") or {}, "anomalies": state.get("anomalies") or [],
        "notes": state.get("notes") or [], "original": state.get("original"),
        "depth": state.get("depth"), "attended": any(t.get("attended") for t in trials),
        "effects": [describe_effect(e) for e in effects if isinstance(e, dict)],
        "daily": snapshot.get("daily"), "calendar": snapshot.get("calendar"),
        "elapsed": elapsed, "calls": calls, "twin_of": state.get("twin_of"),
        "rewrote": state.get("rewrote"), "started": state.get("started"), "now": last,
        "left": state.get("left"), "unparseable": unparseable, "simulated": None,
        "stopped": state.get("stopped"), "core_done": bool(state.get("core_done")),
    }
    result = analyse(trials, meta)
    write_report(run_dir, result)
    say("=" * 72)
    for bullet in result["bullets"]:
        say("• " + bullet)
    for item in result["fix"]:
        say("→ " + item)
    say("=" * 72)
    say("Report:        %s" % os.path.join(run_dir, "report.md"))
    return 0


def detach(run_dir):
    """Carry on in the background so the terminal can be closed."""
    if not hasattr(os, "fork"):
        say("--detach is not available on this system; carrying on in the foreground.")
        return False
    pid = os.fork()
    if pid:
        say("\nRunning in the background now.")
        say("  Watch it:  tail -f %s" % os.path.join(run_dir, "console.log"))
        say("  Stop it:   kill -INT %d   (it puts the controller back and writes the report)" % pid)
        os._exit(0)
    os.setsid()
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(null, fd)
    OUT.quiet = True
    return True


def keep_awake():
    """Stop a Mac from sleeping for as long as this process lives."""
    if sys.platform == "darwin" and shutil.which("caffeinate"):
        try:
            subprocess.Popen(["caffeinate", "-i", "-s", "-w", str(os.getpid())])  # noqa: S603, S607
        except OSError:
            pass


def make_zip(run_dir):
    path = run_dir.rstrip("/\\") + ".zip"
    try:
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            for name in sorted(os.listdir(run_dir)):
                if not name.endswith(".tmp"):
                    archive.write(os.path.join(run_dir, name),
                                  os.path.join(os.path.basename(run_dir), name))
    except OSError:
        return None
    return path


def _interrupt(signum, frame):
    raise KeyboardInterrupt


def real_run(args):
    interactive = sys.stdin.isatty() and not args.yes
    resume_dir = args.resume or args.cleanup
    ha_dir = find_ha_config(args.ha_config)
    tz, tz_text = resolve_tz(args.tz, ha_dir)
    clock = RealClock(float(os.environ.get("TRIMLIGHT_LAB_SPEED") or 1))
    say("Trimlight turn-on lab %s" % VERSION)
    say("")
    client_id, secret = resolve_credentials(args, ha_dir, interactive)

    state, trials, long_ago = None, [], False
    if resume_dir:
        run_dir = os.path.abspath(resume_dir)
        try:
            with open(os.path.join(run_dir, "state.json"), encoding="utf-8") as handle:
                state = json.load(handle)
        except (OSError, ValueError):
            raise Abort("%s has no state.json: it is not a run folder of this script."
                        % run_dir) from None
        trials = load_trials(run_dir)
        long_ago = ended_long_ago(run_dir)
    else:
        run_dir = make_run_dir(args.out, datetime.now().astimezone())
    OUT.attach(os.path.join(run_dir, "console.log"))
    journal = Journal(run_dir, clock, tz)
    journal.event("start", version=VERSION, argv=[a for a in sys.argv[1:] if "secret" not in a],
                  mode="cleanup" if args.cleanup else "resume" if args.resume else "run",
                  python=sys.version.split()[0], platform=sys.platform, tz=tz_text,
                  inside_ha=bool(ha_dir))
    human = TerminalHuman() if interactive else NoHuman()
    depth = "quick" if args.quick else "deep" if args.deep else "standard"
    if state:
        depth = state.get("depth", depth)
    opts = {"depth": depth, "seed": args.seed, "device": args.device, "focus": args.focus,
            "attended": False, "rewrite_ok": bool(args.allow_resave)}
    cloud = Cloud(HttpTransport(client_id, secret, clock), clock, journal, tz)
    lab = Lab(cloud, clock, journal, human, opts, state)
    lab.trials = trials
    lab.done = {t["key"] for t in trials}
    lab.count = len(trials)

    say("Results folder: %s" % run_dir)
    say("Clock sent to the controller: %s" % tz_text)
    lab.pick_device()

    if args.cleanup:
        calib = lab.state.get("calib") or {}
        lab.can_identify = bool(calib.get("identify"))
        if isinstance(calib.get("lag"), (int, float)):
            lab.lag = calib["lag"]
        lab.read()
        lab.roles = lab.state.get("roles") or {}
        if long_ago:
            say("That run ended a while ago, so the switch and the effect are left the way"
                " they are now.")
        lab.cleanup(as_found=long_ago)
        return 0

    if not resume_dir:
        say("")
        say("Before it starts:")
        say("  1. In Home Assistant, disable the Trimlight integration for the duration:")
        say("     Settings > Devices & services > Trimlight > three-dot menu > Disable.")
        say("     (Its polling and your automations would otherwise mix into the results.)")
        say("  2. Close the Trimlight app on your phone.")
        say("  3. The lights will switch on and off for the whole run.")
        human.pause("Press Enter when that is done.")
    say("")
    lab.preflight(resumed=bool(resume_dir))

    say("")
    say("Controller: %s (%s), firmware %s, %d saved effects." % (
        lab.device.get("name"), lab.device.get("id"), lab.device.get("fw") or "unknown",
        len(lab.effects)))
    labels = {"F": "the effect under investigation", "H": "Home Assistant's colour slot",
              "A": "one of yours: only ever selected, never saved",
              "A2": "one of yours: used as 'a different effect'"}
    for role in ("F", "H", "A", "A2"):
        if role in lab.roles:
            say("  %-22.22s %s" % (lab.roles[role]["name"], labels[role]))
    extra = sum(1 for role in lab.roles if role.startswith("E"))
    if extra:
        say("  plus %d more of yours, each tried twice" % extra)
    say("  plus up to three temporary effects named 'LAB …', deleted at the end")
    say("")

    if interactive and not resume_dir:
        lab.attended = not args.no_watch and human.confirm(
            "Can you see the lights for the next 30 minutes? I will ask 'lit or dark?' about"
            " 25 times. Your eyes are the only check that 'reports on' means 'is lit'.",
            default=True)
        if "A" in lab.roles and not args.allow_resave:
            name = lab.roles["A"]["name"]
            opts["rewrite_ok"] = human.confirm(
                "Optional: if '%s' turns out to come back fine after a power-on, re-save it"
                " through the API, unchanged, to see whether that alone breaks it. If it"
                " does, opening it in the Trimlight app and saving it again undoes that."
                " Include this?" % name, default=False)
    elif resume_dir:
        lab.attended = False
    lab.opts["attended"] = lab.attended
    total = lab.estimate_plan()
    done_before = sum(1 for _ in trials)
    say("")
    say("This is the %s run: about %s%s." % (
        depth, fmt_dur(total), " in all (%d trials already done)" % done_before
        if done_before else ""))
    say("The main answer arrives after roughly the first third. Ctrl-C at any point stops"
        " cleanly: it puts the controller back and still writes the report.")
    if interactive:
        human.pause("Press Enter to start.")
    journal.event("plan", depth=depth, attended=lab.attended, rewrite_ok=opts["rewrite_ok"],
                  estimate=total)

    if args.detach and detach(run_dir):
        human.gone = True
    keep_awake()
    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _interrupt)

    lab.started = clock.now()
    code = 0
    try:
        lab.run()
    except KeyboardInterrupt:
        lab.state["stopped"] = "it was stopped by hand after %s." % fmt_dur(
            clock.now() - lab.started)
        say("\nStopping. Give it a minute to put the controller back…")
    except Abort as err:
        lab.state["stopped"] = str(err)
        say("\n! " + str(err))
        code = 1
    except Exception as err:  # whatever happens, clean up and report
        import traceback

        lab.state["stopped"] = "the script hit an error (%s: %s)." % (type(err).__name__, err)
        journal.event("crash", trace=traceback.format_exc())
        say("\n! The script hit an error: %s: %s" % (type(err).__name__, err))
        code = 1
    try:
        lab.cleanup()
    except KeyboardInterrupt:
        say("  Restore skipped. Finish it later with:  python3 %s --cleanup %s"
            % (sys.argv[0], run_dir))
    except Exception as err:  # cleanup is best-effort; say how to finish it
        say("  ! Could not put everything back (%s). Finish it later with:  python3 %s"
            " --cleanup %s" % (err, sys.argv[0], run_dir))
    result = lab.checkpoint(final=True)
    archive = make_zip(run_dir)
    say("")
    say("=" * 72)
    for bullet in result["bullets"]:
        say("• " + bullet)
    for item in result["fix"]:
        say("→ " + item)
    say("=" * 72)
    say("Report:        %s" % os.path.join(run_dir, "report.md"))
    if archive:
        say("Attach this:   %s" % archive)
    if lab.state.get("stopped"):
        say("Continue it:   python3 %s --resume %s" % (sys.argv[0], run_dir))
    say("Now re-enable the Trimlight integration in Home Assistant.")
    return code


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Find out which commands light a Trimlight Edge controller from off.")
    depth = parser.add_mutually_exclusive_group()
    depth.add_argument("--quick", action="store_true", help="a shorter run, 2 to 3 hours")
    depth.add_argument("--deep", action="store_true",
                       help="the longest run, 12 hours or more: more repeats, and up to 2 hours"
                            " off before a turn-on")
    parser.add_argument("--client-id", help="Trimlight Client ID (or TRIMLIGHT_CLIENT_ID)")
    parser.add_argument("--client-secret",
                        help="Trimlight Client Secret (or TRIMLIGHT_CLIENT_SECRET)")
    parser.add_argument("--device", help="controller name, when the account has several")
    parser.add_argument("--focus", action="append",
                        help="name of the effect to investigate (default: NEW YEAR, else the"
                             " one the controller was last showing)")
    parser.add_argument("--tz", help="the home's time zone, e.g. America/Chicago")
    parser.add_argument("--ha-config", help="Home Assistant's config folder, if not /config")
    parser.add_argument("--out", help="folder to write the results into")
    parser.add_argument("--yes", action="store_true",
                        help="ask nothing: no watched trials, defaults everywhere")
    parser.add_argument("--no-watch", action="store_true",
                        help="skip the trials that ask whether the lights are lit")
    parser.add_argument("--allow-resave", action="store_true",
                        help="include the experiment that re-saves one of your own effects")
    parser.add_argument("--detach", action="store_true",
                        help="after the questions, keep running in the background")
    earlier = parser.add_mutually_exclusive_group()
    earlier.add_argument("--resume", metavar="DIR", help="continue an interrupted run")
    earlier.add_argument("--cleanup", metavar="DIR",
                         help="only undo what a run left on the controller")
    earlier.add_argument("--report", metavar="DIR",
                         help="write a run's report again from its records; nothing is sent"
                              " to the controller, and no credentials are needed")
    parser.add_argument("--seed", type=int, default=20261207, help=argparse.SUPPRESS)
    parser.add_argument("--simulate", choices=sorted(SIM_MODELS), help=argparse.SUPPRESS)
    parser.add_argument("--selftest", action="store_true",
                        help="check this script's diagnoses against simulated controllers")
    parser.add_argument("--keep", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.selftest:
        return 1 if selftest(args.keep) else 0
    if args.simulate:
        run_dir = make_run_dir(args.out, datetime.now().astimezone())
        OUT.attach(os.path.join(run_dir, "console.log"))
        depth_name = "quick" if args.quick else "deep" if args.deep else "standard"
        result = simulate(args.simulate, run_dir, depth=depth_name, watched=not args.no_watch,
                          seed=args.seed)
        say("")
        for bullet in result["bullets"]:
            say("• " + bullet)
        for item in result["fix"]:
            say("→ " + item)
        say("Report: %s" % os.path.join(run_dir, "report.md"))
        return 0
    try:
        if args.report:
            return report_only(args.report)
        return real_run(args)
    except Abort as err:
        say("\n! " + str(err))
        return 1
    except KeyboardInterrupt:
        say("\nStopped before anything was changed.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
