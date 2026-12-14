#!/usr/bin/env python3
"""Trimlight Edge preview probe.

Finds out what a Trimlight Edge controller does with the cloud's preview
command, the one the ``trimlight_edge.show_pattern`` action is built on (GitHub
issue #29): POST /v1/oauth/resources/device/effect/preview, which plays a
pattern without saving it (Trimlight V2 API docs, sections 10 and 11).

The cloud answers "success" whether or not the controller acts on a command,
so every test is checked two ways: by asking the controller what it is
showing, and, if you are watching, by asking you.

On your controller and firmware, it answers:
  * whether a preview of a custom pattern shows, and of a built-in effect;
  * whether the controller's report shows a running preview, and how (the
    docs say with effect id -1);
  * whether the brightness sent with a preview is applied;
  * which payloads work: short or padded pixel lists, 30 colours, and the
    category numbering;
  * whether two previews in quick succession both arrive;
  * whether a preview stays up while the controller is polled every 30 s;
  * what the controller shows when switched off and on again afterwards;
  * which command sequence lights the strip with a pattern from off, timed
    against polling the way Home Assistant 1.4.1 times its turn-ons;
  * whether a preview takes the controller off its timer.
If short pixel lists, or custom patterns at all, do not show, the rest of the
run uses the form that did, so one run still answers everything else.

What it changes, and puts back at the end (also on Ctrl-C): it switches the
lights on and off, shows your saved effects, and shows test patterns with
preview. It never saves, changes or deletes an effect, a schedule or a
setting. At the end it puts back the switch state (off, on, or on its timer)
and the effect the controller was showing when it started.

    python3 trimlight_preview_probe.py             # about 25 minutes
    python3 trimlight_preview_probe.py --quick     # about 15 minutes
    python3 trimlight_preview_probe.py --lit-only  # about 10: skips the tests from off
    python3 trimlight_preview_probe.py --report DIR   # write a run's report again

Nothing but Python 3.9 or newer is needed; the python3 that comes with macOS
will do (the first time, it may offer to install Apple's command line tools). Credentials are the Trimlight Client ID and Client Secret that Home
Assistant uses: the script asks for them, or takes TRIMLIGHT_CLIENT_ID and
TRIMLIGHT_CLIENT_SECRET. They are never printed or written to disk, and the
device id is masked in every file.

Before it starts, disable the Trimlight integration in Home Assistant and
close the Trimlight app. Their polling changes what a controller that is off
does with the commands it is sent, which is part of what is measured here.

Everything it sees goes into a new folder next to where it was started: a
readable report.md, and a zip of the raw records to send back.
"""

from __future__ import annotations

import argparse
import base64
import colorsys
import getpass
import hashlib
import hmac
import json
import os
import shutil
import signal
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone

VERSION = "1.0"

# TRIMLIGHT_PROBE_API and TRIMLIGHT_PROBE_SPEED exist for testing this script
# against a stand-in for the cloud; neither is of use on a real controller.
API_BASE_URL = os.environ.get("TRIMLIGHT_PROBE_API") or "https://trimlight.ledhue.com/trimlight"

# The same spacing the Home Assistant integration leaves between requests.
# The cloud answers error 20000 to requests sent closer together.
SPACING = 0.3
READ_SPACING = 0.4
HTTP_TIMEOUT = 10.0

SWITCH_OFF, SWITCH_MANUAL, SWITCH_TIMER = 0, 1, 2
SWITCH_NAMES = {SWITCH_OFF: "off", SWITCH_MANUAL: "on", SWITCH_TIMER: "on its timer"}

AUTH_CODES = frozenset({10001, 10002, 12001})
RATE_LIMIT_CODE = 20000

HA_COLOR_NAME = "HA Color"
MAX_PIXEL_ENTRIES = 30

# Timings from scripts/trimlight_lab.py's measurements of a controller
# (firmware 1.17.75), the ones Home Assistant 1.4.1 is built on:
#
# The cloud holds a fresh report this long after the controller is asked
# for one.
REPORT_SETTLE = 1.5
# A controller that is off and has been asked to report loses what it is sent
# for some seconds after; Home Assistant keeps this far clear of the request.
CLEARANCE = 9.0
# A controller coming on from off takes nothing else for about five seconds.
WAKE_SETTLE = 7.0
# How long each trial from off keeps the lights off before the "poll".
OFF_DWELL = 16.0
# A report asked for 3 s after the strip came on still said "off"; asked for
# 8 s after, it said "on". Reads that decide whether it came on wait this long.
REPORTS_ON_AFTER = 10.0
# When the controller is read back after a command: seconds after the cloud
# answered the last one.
OBS_LIT = (1.0, 8.0)
OBS_FROM_OFF = (4.0, 10.0, 16.0)

ANSWER_TIMEOUT = 90


class Abort(Exception):
    """Stop the run in an orderly way: put the controller back, write the report."""


# --------------------------------------------------------------------------- #
# Console                                                                      #
# --------------------------------------------------------------------------- #


class Console:
    """Prints to the terminal and keeps a copy in the run folder."""

    def __init__(self):
        self._fh = None

    def attach(self, path):
        self.detach()
        self._fh = open(path, "a", encoding="utf-8")  # open for the whole run

    def detach(self):
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None

    def say(self, text=""):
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
    minutes, secs = divmod(rest, 60)
    if hours:
        return "%dh%02dm" % (hours, minutes)
    if minutes:
        return "%dm%02ds" % (minutes, secs) if secs and minutes < 10 else "%dm" % minutes
    return "%ds" % secs


def cap(text):
    """Upper-case the first letter only."""
    return text[:1].upper() + text[1:]


def mask_id(value):
    text = str(value or "")
    return "..." + text[-4:] if len(text) > 4 else "..."


def jdump(obj):
    return json.dumps(obj, separators=(",", ":"), sort_keys=True, default=str)


# --------------------------------------------------------------------------- #
# Clock                                                                        #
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
        except Exception:  # noqa: S110 - optional, any failure means "absent"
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
            # Socket timeouts and dropped connections are OSError subclasses.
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
# Records                                                                      #
# --------------------------------------------------------------------------- #


class Journal:
    """Everything the run sees, written as it happens."""

    def __init__(self, run_dir, clock, tz):
        self.dir = run_dir
        self.clock = clock
        self.tz = tz
        # Both stay open for the whole run.
        self._events = open(os.path.join(run_dir, "events.jsonl"), "a", encoding="utf-8")
        self._steps = open(os.path.join(run_dir, "steps.jsonl"), "a", encoding="utf-8")

    def stamp(self):
        return datetime.fromtimestamp(self.clock.wall(), self.tz).isoformat(timespec="milliseconds")

    def event(self, _kind, **data):
        data["k"] = _kind
        data["t"] = self.stamp()
        self._write(self._events, data)

    def step(self, record):
        self._write(self._steps, record)

    @staticmethod
    def _write(handle, obj):
        try:
            handle.write(jdump(obj) + "\n")
            handle.flush()
        except (OSError, ValueError):
            pass

    def close(self):
        for handle in (self._events, self._steps):
            try:
                handle.close()
            except OSError:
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
# The cloud API: only the calls that change nothing stored                     #
# --------------------------------------------------------------------------- #


class Cloud:
    def __init__(self, transport, clock, journal, tz):
        self.transport = transport
        self.clock = clock
        self.journal = journal
        self.tz = tz
        self.device_id = None
        self.stats = {"calls": 0, "failed": 0, "rate_limited": 0, "retried": 0}
        # Whether anything has been sent that changes what the lights do.
        self.changed = False

    def current_date(self):
        """The date block the API wants. It sets the controller's own clock,
        which runs its timers, so it has to be the home's local time."""
        now = datetime.fromtimestamp(self.clock.wall(), self.tz)
        return {
            "year": now.year - 2000,
            "month": now.month,
            "day": now.day,
            "weekday": now.isoweekday() % 7 + 1,  # API: Sunday=1 ... Saturday=7
            "hours": now.hour,
            "minutes": now.minute,
            "seconds": now.second,
        }

    def call(self, op, method, path, body, attempts=3, gap=SPACING, quiet=False):
        reply = self.transport.send(method, path, body, attempts=attempts, gap=gap)
        self.stats["calls"] += 1
        if not reply.ok:
            self.stats["failed"] += 1
        if reply.attempts > 1:
            self.stats["retried"] += 1
        if reply.code == RATE_LIMIT_CODE:
            self.stats["rate_limited"] += 1
        self.journal.event("api", op=op, body=None if quiet else scrub(body.get("payload")),
                           code=reply.code, desc=reply.desc, ms=reply.ms, tries=reply.attempts,
                           err=reply.error,
                           answer=None if quiet else scrub(reply.payload))
        if reply.code in AUTH_CODES or reply.http in (401, 403):
            raise Abort(
                "Trimlight rejected the Client ID / Client Secret (%s). Check them"
                " and start again." % reply.problem()
            )
        return reply

    def command(self, op, path, payload, gap):
        """Send a command; once more if the cloud says it came too soon."""
        self.changed = True
        body = {"deviceId": self.device_id, "payload": payload}
        reply = self.call(op, "POST", path, body, gap=gap)
        if reply.code == RATE_LIMIT_CODE:
            self.clock.sleep(2.0)
            reply = self.call(op, "POST", path, body, gap=gap)
        return reply

    def devices(self):
        return self.call("devices", "GET", "/v1/oauth/resources/devices", {"page": 0},
                         quiet=True)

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
        return self.command("switch", "/v1/oauth/resources/device/update",
                            {"switchState": state}, gap)

    def view(self, effect_id, gap=SPACING):
        return self.command("view", "/v1/oauth/resources/device/effect/view",
                            {"id": effect_id}, gap)

    def preview(self, payload, gap=SPACING):
        return self.command("preview", "/v1/oauth/resources/device/effect/preview",
                            payload, gap)


# --------------------------------------------------------------------------- #
# Patterns and how to recognise them in a report                               #
# --------------------------------------------------------------------------- #

RED, WHITE, BLUE, YELLOW = 0xFF0000, 0xFFFFFF, 0x0000FF, 0xFFC800
GREEN, PURPLE, ORANGE, CYAN, MAGENTA = 0x00FF00, 0x8000FF, 0xFF5000, 0x00FFFF, 0xFF00FF

# API docs appendix [5] and two entries of appendix [4].
CUSTOM_MODES = (
    "static", "chase forward", "chase backward", "chase middle to out",
    "chase out to middle", "stars", "breath", "comet forward", "comet backward",
    "comet middle to out", "comet out to middle", "wave forward", "wave backward",
    "wave middle to out", "wave out to middle", "strobe", "solid fade",
)
BUILTIN_NAMES = {0: "Rainbow Gradual Chase", 42: "Cyan Wave"}


class Pattern:
    def __init__(self, key, looks, payload):
        self.key = key
        self.looks = looks  # what a person sees, for the questions
        self.payload = payload


def custom(key, looks, colors, counts, mode=0, speed=100, brightness=255, padded=False,
           category=1):
    """A custom pattern: the colours in order, each over ``count`` bulbs, repeated."""
    pixels = [{"index": i, "count": counts[i], "color": color, "disable": False}
              for i, color in enumerate(colors)]
    if padded:
        pixels += [{"index": i, "count": 0, "color": 0, "disable": False}
                   for i in range(len(pixels), MAX_PIXEL_ENTRIES)]
    return Pattern(key, looks, {"category": category, "mode": mode, "speed": speed,
                                "brightness": brightness, "pixels": pixels})


def hue_sweep(n):
    """``n`` colours evenly round the colour wheel, as API colour integers."""
    out = []
    for i in range(n):
        r, g, b = colorsys.hsv_to_rgb(i / n, 1.0, 1.0)
        out.append((round(r * 255) << 16) | (round(g * 255) << 8) | round(b * 255))
    return out


def builtin(key, looks, mode, pixel_len, reverse=False, speed=100, brightness=255):
    return Pattern(key, looks, {"category": 0, "mode": mode, "speed": speed,
                                "brightness": brightness, "pixelLen": pixel_len,
                                "reverse": reverse})


P = {p.key: p for p in (
    custom("red_white", "red and white blocks, about 4 bulbs each", [RED, WHITE], [4, 4]),
    custom("purple_chase", "purple and white blocks moving along the strip",
           [PURPLE, WHITE], [3, 3], mode=1, speed=200),
    builtin("cyan_wave", "the built-in 'Cyan Wave': cyan waves moving along the strip", 42, 10),
    builtin("rainbow", "the built-in 'Rainbow Gradual Chase': a rainbow moving along the"
            " strip", 0, 30, reverse=True, speed=150),
    custom("solid_green", "the whole strip solid green", [GREEN], [1], brightness=200),
    custom("blue_yellow_padded", "blue and yellow blocks, about 4 bulbs each",
           [BLUE, YELLOW], [4, 4], padded=True),
    custom("thirty", "a rainbow of many colours, 2 bulbs each", hue_sweep(MAX_PIXEL_ENTRIES),
           [2] * MAX_PIXEL_ENTRIES),
    custom("red_white_dim", "red and white blocks, dim", [RED, WHITE], [4, 4], brightness=40),
    custom("green_white_cat2", "green and white blocks, about 2 bulbs each",
           [GREEN, WHITE], [2, 2], category=2),
    custom("orange_white", "orange and white blocks", [ORANGE, WHITE], [4, 4]),
    custom("cyan_magenta", "cyan and magenta blocks", [CYAN, MAGENTA], [4, 4]),
    custom("white_blue", "white and blue blocks, about 5 bulbs each", [WHITE, BLUE], [5, 5]),
    custom("blue_yellow", "blue and yellow blocks", [BLUE, YELLOW], [4, 4]),
    custom("green_white", "green and white blocks", [GREEN, WHITE], [4, 4]),
    custom("purple_white", "purple and white blocks", [PURPLE, WHITE], [4, 4]),
)}


def pad_payload(payload):
    """The same custom payload with its pixel list padded to 30 entries."""
    payload = dict(payload)
    pixels = list(payload.get("pixels") or [])
    pixels += [{"index": i, "count": 0, "color": 0, "disable": False}
               for i in range(len(pixels), MAX_PIXEL_ENTRIES)]
    payload["pixels"] = pixels
    return payload


def padded_copy(pattern):
    return Pattern(pattern.key + "_padded", pattern.looks, pad_payload(pattern.payload))


# Built-in effects that stand in for the custom test patterns, for a
# controller that shows built-in previews only (API docs appendix [4]).
BUILTIN_STANDIN = {p.key: p for p in (
    builtin("red_white", "the built-in 'Red White Wave': red and white waves", 50, 10),
    builtin("red_white_dim", "the built-in 'Red White Wave', dim", 50, 10, brightness=40),
    builtin("orange_white", "the built-in 'Red Yellow Wave': red and yellow waves", 47, 10),
    builtin("cyan_magenta", "the built-in 'Cyan Purple Wave': cyan and purple waves", 63, 10),
    builtin("white_blue", "the built-in 'Blue White Wave': blue and white waves", 59, 10),
    builtin("blue_yellow", "the built-in 'Blue Yellow Wave': blue and yellow waves", 56, 10),
    builtin("green_white", "the built-in 'Green White Wave': green and white waves", 55, 10),
    builtin("purple_white", "the built-in 'Purple White Wave': purple and white waves", 65, 10),
)}
FORMS = {
    "compact": "custom patterns with only the colours used",
    "padded": "custom patterns padded to 30 entries, because the short list did not show",
    "builtin": "built-in effects in place of custom patterns, because no custom pattern showed",
}


def lit_entries(effect):
    """The pixel entries that light something, as (count, colour), in order."""
    out = []
    for pixel in (effect or {}).get("pixels") or []:
        if isinstance(pixel, dict) and isinstance(pixel.get("count"), int) \
                and pixel["count"] > 0 and not pixel.get("disable"):
            out.append((pixel["count"], pixel.get("color")))
    return tuple(out)


def kind_of(effect):
    """'custom', 'built-in', or None, from the effect's shape (as the integration does)."""
    if not isinstance(effect, dict) or not effect:
        return None
    if lit_entries(effect):
        return "custom"
    if effect.get("pixelLen") is not None:
        return "built-in"
    return {0: "built-in", 1: "custom", 2: "custom"}.get(effect.get("category"))


def signature(effect):
    """Identify an effect by what it displays, ignoring id, name and brightness."""
    return (kind_of(effect), effect.get("mode"), effect.get("speed"),
            lit_entries(effect) or None, effect.get("pixelLen"), effect.get("reverse"))


def identify(current, effects):
    """Which saved effect a reported ``currentEffect`` is: (effect, how, candidates)."""
    if not isinstance(current, dict) or not current:
        return None, "none", []
    current_id = current.get("id")
    if current_id is not None and current_id != -1:
        by_id = [e for e in effects if e.get("id") == current_id]
        if len(by_id) == 1:
            return by_id[0], "id", by_id
    wanted = signature(current)
    same = [e for e in effects if signature(e) == wanted]
    if len(same) == 1:
        return same[0], "content", same
    return None, ("ambiguous" if same else "none"), same


def shows_payload(current, payload):
    """Does a reported ``currentEffect`` show what ``payload`` sent? True, False or None."""
    if not isinstance(current, dict) or not current:
        return None
    if payload.get("category") == 0:
        if kind_of(current) == "custom":
            return False
        return current.get("mode") == payload.get("mode")
    return current.get("mode") == payload.get("mode") \
        and lit_entries(current) == lit_entries(payload)


def payload_from(current):
    """A preview payload that shows what a reported ``currentEffect`` shows."""
    kind = kind_of(current)
    base = {
        "mode": current.get("mode", 0),
        "speed": current.get("speed", 100),
        "brightness": current.get("brightness", 255),
    }
    if kind == "custom" and lit_entries(current):
        pixels = [{"index": i, "count": count, "color": color, "disable": False}
                  for i, (count, color) in enumerate(lit_entries(current))]
        return dict(base, category=1, pixels=pixels)
    if kind == "built-in" and current.get("pixelLen") is not None:
        return dict(base, category=0, pixelLen=current["pixelLen"],
                    reverse=bool(current.get("reverse")))
    return None


def describe_payload(payload):
    if not isinstance(payload, dict):
        return "?"
    if payload.get("category") == 0:
        name = BUILTIN_NAMES.get(payload.get("mode"))
        return "built-in %s%s, pixelLen %s%s, speed %s, brightness %s" % (
            payload.get("mode"), " (%s)" % name if name else "", payload.get("pixelLen"),
            ", reversed" if payload.get("reverse") else "", payload.get("speed"),
            payload.get("brightness"))
    mode = payload.get("mode")
    mode_name = CUSTOM_MODES[mode] if isinstance(mode, int) and 0 <= mode < len(CUSTOM_MODES) \
        else "mode %s" % mode
    entries = lit_entries(payload)
    return "custom (category %s), %s, %d colour%s, counts %s, %d entr%s sent, speed %s," \
        " brightness %s" % (
            payload.get("category"), mode_name, len(entries), "" if len(entries) == 1 else "s",
            [count for count, _ in entries], len(payload.get("pixels") or []),
            "y" if len(payload.get("pixels") or []) == 1 else "ies", payload.get("speed"),
            payload.get("brightness"))


# --------------------------------------------------------------------------- #
# The controller's own timer                                                   #
# --------------------------------------------------------------------------- #


def _minutes(obj):
    if not isinstance(obj, dict):
        return None
    try:
        hours = int(obj.get("hours", obj.get("hour")))
        minutes = int(obj.get("minutes", obj.get("minute")))
    except (TypeError, ValueError):
        return None
    if not (0 <= hours <= 24 and 0 <= minutes <= 60):
        return None
    total = hours * 60 + minutes
    if total == 24 * 60:
        return 0
    return total if total < 24 * 60 else None


def schedule_says_on(detail, now):
    """Whether the controller's own timer has the lights on now: True, False, or None."""
    minute = now.hour * 60 + now.minute
    decided = False
    for source in ("daily", "calendar"):
        for entry in detail.get(source) or []:
            if not isinstance(entry, dict) or not entry.get("enable", True):
                continue
            start, end = _minutes(entry.get("startTime")), _minutes(entry.get("endTime"))
            if start is None or end is None or start == end:
                continue
            if source == "daily":
                repetition, weekend = entry.get("repetition"), now.weekday() >= 5
                today = not ((repetition == 2 and weekend) or (repetition == 3 and not weekend))
            else:
                try:
                    first = (int(entry["startDate"]["month"]), int(entry["startDate"]["day"]))
                    last = (int(entry["endDate"]["month"]), int(entry["endDate"]["day"]))
                except (KeyError, TypeError, ValueError):
                    continue
                day = (now.month, now.day)
                today = first <= day <= last if first <= last else (day >= first or day <= last)
            inside = start <= minute < end if start < end else (minute >= start or minute < end)
            if inside and today:
                return True
            decided = True
    return False if decided else None


# --------------------------------------------------------------------------- #
# The person watching                                                          #
# --------------------------------------------------------------------------- #
# A choice is (key, what it means to the person, what it means to a simulated
# controller in this script's tests).


def show_choices(pattern):
    return [("y", "yes", ("shows", pattern.payload)),
            ("o", "lit, but something else", ("lit",)),
            ("n", "dark", ("dark",))]


def saved_choices(effect):
    return [("y", "yes", ("shows_saved", effect.get("id"))),
            ("o", "lit, but something else", ("lit",)),
            ("n", "dark", ("dark",))]


class TerminalHuman:
    interactive = True

    def __init__(self, answer_timeout=ANSWER_TIMEOUT):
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

    def ask(self, prompt, choices):
        if self.gone:
            return None
        say("\a  >> %s" % prompt)
        say("     %s   Enter = can't tell" % "   ".join(
            "%s = %s" % (key, label) for key, label, _ in choices))
        line = self._readline(self._timeout)
        if line is None:
            self._misses += 1
            if self._misses >= 2 and not self.gone:
                self.gone = True
                say("     No answer twice in a row, so I'll stop asking. The run carries on"
                    " by itself.")
            return None
        self._misses = 0
        first = line.lower()[:1]
        return next((key for key, _, _ in choices if key == first), None)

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


class NoHuman:
    """Nobody is watching: every question goes unanswered."""

    interactive = False
    gone = True

    def ask(self, prompt, choices):
        return None

    def confirm(self, prompt, default=False):
        return default

    def pause(self, prompt):
        return None

    def choose(self, prompt, options):
        return None


# --------------------------------------------------------------------------- #
# The tests                                                                    #
# --------------------------------------------------------------------------- #

TESTS = {
    "custom_compact": ("lit", "custom pattern, only the colours used (red and white, static)"),
    "chase": ("lit", "custom pattern, animated (purple and white, chase forward)"),
    "builtin_42": ("lit", "built-in effect 42 (Cyan Wave)"),
    "builtin_0": ("lit", "built-in effect 0 (Rainbow Gradual Chase)"),
    "solid": ("lit", "one colour on one bulb, repeated (what a colour pick would send)"),
    "padded": ("lit", "custom pattern, pixel list padded to 30 entries (blue and yellow)"),
    "thirty": ("lit", "custom pattern with 30 colours, the most a pattern can have"),
    "brightness": ("lit", "the same pattern at brightness 40, right after 255"),
    "category2": ("lit", "custom pattern sent as category 2 (the numbering of the docs' example)"),
    "back_to_back": ("lit", "two previews 0.3 s apart"),
    "soak": ("lit", "a preview left up while the controller is polled every 30 s"),
    "power_cycle": ("lit", "switched off and on again after a preview"),
    "control": ("off", "power on, show the saved effect (Home Assistant's turn-on)"),
    "on_preview": ("off", "power on, preview"),
    "wake_preview": ("off", "power on, show the saved effect, wait 7 s, power on, preview"),
    "on_preview_again": ("off", "power on, preview, wait 7 s, power on, preview again"),
    "on_on_preview": ("off", "power on twice, wait 7 s, power on, preview"),
    "timer": ("timer", "a preview while the controller is on its own timer"),
}
CUSTOM_TESTS = ("custom_compact", "chase", "solid", "padded")
BUILTIN_TESTS = ("builtin_42", "builtin_0")
OFF_TESTS = ("control", "on_preview", "wake_preview", "on_preview_again", "on_on_preview")
NEEDS_SAVED = ("control", "wake_preview")

SEQUENCES = {
    "control": [("on",), ("view",)],
    "on_preview": [("on",), ("preview",)],
    "wake_preview": [("on",), ("view",), ("wait", WAKE_SETTLE), ("on",), ("preview",)],
    "on_preview_again": [("on",), ("preview",), ("wait", WAKE_SETTLE), ("on",), ("preview",)],
    "on_on_preview": [("on",), ("on",), ("wait", WAKE_SETTLE), ("on",), ("preview",)],
}
SEQUENCE_PATTERNS = {
    "on_preview": "blue_yellow",
    "wake_preview": "green_white",
    "on_preview_again": "purple_white",
    "on_on_preview": "orange_white",
}
PLAN_OFF = {
    "standard": ("control", "on_preview", "wake_preview", "on_preview_again", "on_on_preview",
                 "on_preview", "wake_preview", "on_preview_again", "control", "on_on_preview",
                 "on_preview", "wake_preview", "on_preview_again"),
    "quick": ("control", "on_preview", "wake_preview", "on_preview_again", "on_on_preview",
              "on_preview", "wake_preview"),
}


class Probe:
    def __init__(self, cloud, clock, journal, human, opts):
        self.cloud = cloud
        self.clock = clock
        self.journal = journal
        self.human = human
        self.opts = opts
        self.meta = {"version": VERSION, "notes": [], "anomalies": [],
                     "opts": {k: v for k, v in opts.items()}}
        self.records = []
        self.effects = []
        self.detail = {}
        self.S = None  # the saved effect the strip is brought on with
        self.N = None  # a different saved effect
        self.start = None
        self.last_notify = None
        self.watching = False
        self.form_used = None
        self.started = clock.now()

    # ----- bookkeeping ------------------------------------------------------ #

    def note(self, text):
        self.meta["notes"].append(text)
        self.journal.event("note", text=text)

    def anomaly(self, kind, **data):
        data["kind"] = kind
        data["at"] = self.journal.stamp()
        self.meta["anomalies"].append(data)
        self.journal.event("anomaly", **data)

    def save_meta(self):
        self.meta["api"] = dict(self.cloud.stats)
        self.journal.save_json("meta.json", self.meta)

    def new_record(self, test, pattern=None, n=1):
        rec = {"test": test, "n": n, "part": TESTS[test][0], "at": self.journal.stamp(),
               "obs": [], "eyes": None}
        if pattern is not None:
            rec.update(pattern=pattern.key, sent=pattern.payload, looks=pattern.looks)
        return rec

    def keep(self, rec):
        judge(rec)
        self.records.append(rec)
        self.journal.step(rec)
        self.save_meta()
        say("    -> %s" % outcome_text(rec))

    def local_now(self):
        return datetime.fromtimestamp(self.clock.wall(), self.cloud.tz)

    # ----- the controller ---------------------------------------------------- #

    def pick_device(self):
        reply = self.cloud.devices()
        if not reply.ok:
            raise Abort("Could not list your Trimlight controllers: %s" % reply.problem())
        data = reply.payload.get("data") if isinstance(reply.payload, dict) else None
        devices = [d for d in data or [] if isinstance(d, dict) and d.get("deviceId")]
        if not devices:
            raise Abort("The Trimlight account has no controllers.")
        wanted = self.opts.get("device")
        chosen = None
        if wanted:
            low = str(wanted).lower()
            for dev in devices:
                if low == str(dev.get("name", "")).lower() or (
                        len(low) >= 4 and str(dev["deviceId"]).lower().endswith(low)):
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
        self.meta["device"] = {
            "name": chosen.get("name"),
            "id": mask_id(chosen["deviceId"]),
            "fw": chosen.get("fwVersionName"),
            "list_fields": sorted(k for k in chosen if k != "deviceId"),
        }
        if chosen.get("connectivity") != 1:
            raise Abort("The controller '%s' is offline according to Trimlight's cloud."
                        " Get it back online (check it in the Trimlight app) and start"
                        " again." % chosen.get("name"))

    def effect_by_id(self, effect_id):
        if effect_id is None:
            return None
        return next((e for e in self.effects if e.get("id") == effect_id), None)

    def preflight(self):
        """Note how the controller is found, and pick the effect to bring it on with."""
        rd = self.read_ok()
        current = rd["cur"]
        found, how, candidates = identify(current, self.effects)
        self.start = {
            "switch": rd["switch"],
            "current": current,
            "effect_id": found.get("id") if found else None,
            "effect_name": found.get("name") if found else None,
            "how": how,
            "candidates": [e.get("id") for e in candidates],
            "schedule_on": schedule_says_on(self.detail, self.local_now()),
        }
        usable = [e for e in self.effects if e.get("id") not in (None, -1) and e.get("name")]
        if found is not None and found in usable:
            self.S = found
        else:
            self.S = next((e for e in usable if e["name"] != HA_COLOR_NAME), None) \
                or (usable[0] if usable else None)
        self.N = next((e for e in usable if self.S and e.get("id") != self.S.get("id")), None)
        self.meta.update(
            start=self.start,
            S=self.S.get("name") if self.S else None,
            N=self.N.get("name") if self.N else None,
            effects=[{"id": e.get("id"), "name": e.get("name"), "kind": kind_of(e),
                      "mode": e.get("mode")} for e in self.effects],
            detail_keys=sorted(self.detail),
            current_keys=sorted(current) if isinstance(current, dict) else None,
        )
        self.journal.save_json("start_detail.json", scrub(self.detail))
        self.save_meta()

    # ----- reading ------------------------------------------------------------ #

    def read(self):
        """Ask the controller to report, give the report time to arrive, fetch it."""
        notify = self.cloud.notify()
        # Counted even when it failed: the request may still have reached it.
        self.last_notify = notify.done_at
        self.clock.sleep(REPORT_SETTLE)
        reply = self.cloud.get()
        # A reading is timed from when the controller was asked to report.
        rd = {"ok": False, "t": notify.sent_at, "switch": None, "cur": None, "err": None}
        if reply.ok and isinstance(reply.payload, dict):
            detail = reply.payload
            self.detail = detail
            if isinstance(detail.get("effects"), list):
                self.effects = [e for e in detail["effects"] if isinstance(e, dict)]
            current = detail.get("currentEffect")
            rd.update(ok=True, switch=detail.get("switchState"),
                      cur=current if isinstance(current, dict) else None)
        else:
            rd["err"] = reply.problem()
        return rd

    def read_ok(self, tries=5):
        rd = None
        for attempt in range(tries):
            rd = self.read()
            if rd["ok"]:
                return rd
            if attempt < tries - 1:
                say("  ! Could not read the controller (%s); trying again in 15 s" % rd["err"])
                self.anomaly("read_failed", err=rd["err"])
                self.clock.sleep(15.0)
        raise Abort("The controller could not be read for over a minute (%s)." % rd["err"])

    def wait_clearance(self):
        """Wait until the last request to report is CLEARANCE seconds old."""
        if self.last_notify is not None:
            left = self.last_notify + CLEARANCE - self.clock.now()
            if left > 0:
                self.clock.sleep(left)

    def shows_saved(self, rd, effect):
        if not rd["ok"] or effect is None or rd["cur"] is None:
            return None
        found, how, candidates = identify(rd["cur"], self.effects)
        if found is not None:
            return found.get("id") == effect.get("id")
        if how == "ambiguous":
            return None if effect.get("id") in [c.get("id") for c in candidates] else False
        return False

    def describe(self, rd, t_ref, target):
        """One reading, as recorded: what the controller reported, and whether
        that is the ``target`` (("pattern", payload), ("patterns", (a, b)) or
        ("saved", effect))."""
        entry = {"t": round(rd["t"] - t_ref, 1), "ok": rd["ok"]}
        if not rd["ok"]:
            entry["err"] = rd["err"]
            return entry
        current = rd["cur"]
        cur = current or {}
        found, how, _ = identify(current, self.effects)
        entry.update(switch=rd["switch"], id=cur.get("id"), kind=kind_of(cur),
                     mode=cur.get("mode"), speed=cur.get("speed"), bright=cur.get("brightness"),
                     saved=found.get("name") if found else None, how=how, cur=current)
        if target is not None:
            what, thing = target
            if what == "pattern":
                entry["match"] = shows_payload(current, thing)
            elif what == "patterns":
                entry["match_first"] = shows_payload(current, thing[0])
                entry["match"] = shows_payload(current, thing[1])
            elif what == "saved":
                entry["match"] = self.shows_saved(rd, thing)
        return entry

    def observe(self, rec, t_ref, offsets, target, ask=None):
        """Read the controller back ``offsets`` seconds after ``t_ref``.

        ``ask`` is (index, question, choices): the question goes to the person
        watching right after that reading.
        """
        for index, offset in enumerate(offsets):
            wait = t_ref + offset - self.clock.now()
            if wait > 0:
                self.clock.sleep(wait)
            rd = self.read()
            rec["obs"].append(self.describe(rd, t_ref, target))
            if ask is not None and index == ask[0] and self.watching and not self.human.gone:
                rec["eyes"] = self.human.ask(ask[1], ask[2])
                self.journal.event("eyes", test=rec["test"], n=rec["n"], answer=rec["eyes"])

    # ----- getting the strip into a known state -------------------------------- #

    def bring_on(self, effect, purpose):
        """Get the controller on, in manual mode, showing ``effect`` (a saved
        effect), or whatever it comes on with when that is None.

        From off it is sent the way Home Assistant 1.4.1 sends a turn-on: 9 s
        clear of the last request to report, then power on and the effect.
        That lit the measured controller 38 times of 38.
        """
        for attempt in (1, 2, 3):
            rd = self.read_ok()
            if rd["switch"] == SWITCH_MANUAL:
                if effect is None or self.shows_saved(rd, effect) is True:
                    return True
                # A controller that is on takes what it is sent at once.
                self.cloud.view(effect["id"], gap=READ_SPACING)
                self.clock.sleep(2.0)
                rd = self.read_ok()
                if rd["switch"] == SWITCH_MANUAL and self.shows_saved(rd, effect) is not False:
                    return True
                self.anomaly("view_not_taken", purpose=purpose, attempt=attempt)
                continue
            self.wait_clearance()
            if attempt == 1:
                self.cloud.switch(SWITCH_MANUAL, gap=READ_SPACING)
                if effect is not None:
                    self.cloud.view(effect["id"])
                else:
                    self.cloud.switch(SWITCH_MANUAL)
            else:
                # Spread out, so that whichever command the controller lets go
                # by, one after it lights the strip.
                self.cloud.switch(SWITCH_MANUAL, gap=READ_SPACING)
                for item in ((self.N or effect, effect) if effect is not None else (None, None)):
                    self.clock.sleep(3.0)
                    if item is None:
                        self.cloud.switch(SWITCH_MANUAL)
                    else:
                        self.cloud.view(item["id"])
            self.clock.sleep(REPORTS_ON_AFTER)
            rd = self.read_ok()
            if rd["switch"] == SWITCH_MANUAL and (
                    effect is None or self.shows_saved(rd, effect) is not False):
                return True
            self.anomaly("bring_on_failed", purpose=purpose, attempt=attempt,
                         switch=rd["switch"])
        return False

    def go_off_polled(self, rec):
        """Switch off, and leave the controller as Home Assistant's poll does:
        asked to report while off, CLEARANCE seconds ago."""
        self.cloud.switch(SWITCH_OFF, gap=READ_SPACING)
        for attempt in (1, 2):
            t_off = self.clock.now()
            self.clock.sleep(t_off + OFF_DWELL - self.clock.now())
            rd = self.read()  # the poll
            rec["pre"] = {"switch": rd["switch"], "attempt": attempt}
            if not rd["ok"] or rd["switch"] == SWITCH_OFF:
                break
            # The switch-off was sent to a lit controller, so this is unexpected.
            self.anomaly("off_not_taken", test=rec["test"], n=rec["n"], switch=rd["switch"])
            if attempt == 1:
                self.cloud.switch(SWITCH_OFF, gap=READ_SPACING)
        self.wait_clearance()

    # ----- part 1: a controller that is on ------------------------------------- #

    def phase_lit(self):
        say("")
        say("Part 1: previews on a lit controller")
        if not self.bring_on(self.S, "part 1"):
            raise Abort("The controller did not come on. Is Home Assistant's Trimlight"
                        " integration still enabled, or the Trimlight app open?")
        if self.watching and not self.human.gone:
            answer = self.human.ask(
                "Are the lights on now%s?" % (
                    ", showing '%s'" % self.S["name"] if self.S else ""),
                [("y", "yes", ("lit",)), ("n", "no, dark", ("dark",))])
            self.meta["lit_at_start"] = answer
            if answer == "n":
                self.anomaly("dark_but_reported_on", when="start of part 1")
                say("  It reports itself on. Carrying on; the report will say you saw it dark.")
        quick = self.opts["depth"] == "quick"
        # The three forms a pattern can take first, to know which to use after.
        self.lit_show("custom_compact", P["red_white"])
        self.lit_show("padded", P["blue_yellow_padded"])
        self.lit_show("builtin_42", P["cyan_wave"])
        self.form_used = self.pick_form()
        self.meta["form"] = self.form_used
        if self.form_used is None:
            self.note("Neither a custom pattern nor a built-in effect showed in part 1, so the"
                      " rest was skipped.")
            say("  Nothing showed; skipping the rest.")
            return
        if self.form_used != "compact":
            self.note("From here on the tests sent %s." % FORMS[self.form_used])
            say("  From here on: %s." % FORMS[self.form_used])
        if self.form_used != "builtin":
            self.lit_show("chase", self.form(P["purple_chase"]))
            self.lit_show("solid", self.form(P["solid_green"]))
            self.lit_show("thirty", P["thirty"])
        if not quick:
            self.lit_show("builtin_0", P["rainbow"])
        self.lit_brightness()
        if self.form_used != "builtin":
            self.lit_category2()
        self.lit_back_to_back(1, self.form(P["orange_white"]), self.form(P["cyan_magenta"]))
        if not quick:
            self.lit_back_to_back(2, self.form(P["cyan_magenta"]), self.form(P["orange_white"]))
        if self.opts["soak"] > 0:
            self.lit_soak()
        self.lit_power_cycle()

    def pick_form(self):
        """The form of pattern the rest of the run sends: the first that showed."""
        outcomes = {}
        for r in self.records:
            outcomes.setdefault(r["test"], r.get("outcome"))
        for test, form in (("custom_compact", "compact"), ("padded", "padded"),
                           ("builtin_42", "builtin")):
            if outcomes.get(test) == "pattern":
                return form
        if any(outcomes.get(t) is None for t in ("custom_compact", "padded", "builtin_42")):
            return "compact"  # could not be told: carry on as planned
        return None

    def form(self, pattern):
        """``pattern`` in the form the run settled on."""
        if pattern.payload.get("category") not in (1, 2) or self.form_used in (None, "compact"):
            return pattern
        if self.form_used == "padded":
            return padded_copy(pattern)
        return BUILTIN_STANDIN.get(pattern.key, pattern)

    def _send_and_watch(self, rec, pattern, gap=READ_SPACING):
        reply = self.cloud.preview(pattern.payload, gap=gap)
        rec.update(code=reply.code, desc=reply.desc, err=reply.error)
        if reply.code not in (0, None):
            rec["rejected"] = True
            return None
        return reply

    def lit_show(self, test, pattern):
        say("  %s" % cap(TESTS[test][1]))
        rec = self.new_record(test, pattern)
        reply = self._send_and_watch(rec, pattern)
        if reply is not None:
            self.observe(rec, reply.done_at, OBS_LIT, ("pattern", pattern.payload),
                         ask=(0, "Do you see %s?" % pattern.looks, show_choices(pattern)))
        self.keep(rec)

    def lit_brightness(self):
        say("  %s" % cap(TESTS["brightness"][1]))
        bright, dim = self.form(P["red_white"]), self.form(P["red_white_dim"])
        rec = self.new_record("brightness", dim)
        first = self.cloud.preview(bright.payload, gap=READ_SPACING)
        rec["first_code"] = first.code
        if self.watching and not self.human.gone:
            say("     Watch the lights: %s, at full brightness. In about five seconds they"
                " should turn much dimmer." % bright.looks)
        self.clock.sleep(5.0)
        reply = self._send_and_watch(rec, dim, gap=SPACING)
        if first.code not in (0, None):
            rec["rejected"] = True
        elif reply is not None:
            self.observe(rec, reply.done_at, OBS_LIT, ("pattern", dim.payload),
                         ask=(0, "Did the lights just turn clearly dimmer?",
                              [("y", "yes, clearly dimmer", ("bright_below", 128)),
                               ("n", "no", ("bright_at_least", 128))]))
        self.keep(rec)

    def lit_category2(self):
        say("  %s" % cap(TESTS["category2"][1]))
        pattern = self.form(P["green_white_cat2"])
        rec = self.new_record("category2", pattern)
        reply = self._send_and_watch(rec, pattern)
        if reply is not None:
            self.observe(rec, reply.done_at, OBS_LIT, ("pattern", pattern.payload),
                         ask=(0, "Do you see %s?" % pattern.looks, show_choices(pattern)))
        self.keep(rec)

    def lit_back_to_back(self, n, first, second):
        say("  %s (%s, then %s)" % (cap(TESTS["back_to_back"][1]), first.looks, second.looks))
        rec = self.new_record("back_to_back", second, n)
        rec.update(first=first.key, first_sent=first.payload)
        one = self.cloud.preview(first.payload, gap=READ_SPACING)
        two = self.cloud.preview(second.payload, gap=SPACING)
        rec.update(codes=[one.code, two.code], code=two.code, desc=two.desc, err=two.error,
                   gap=round(two.sent_at - one.done_at, 2))
        if one.code not in (0, None) or two.code not in (0, None):
            rec["rejected"] = True
        else:
            self.observe(rec, two.done_at, OBS_LIT, ("patterns", (first.payload, second.payload)),
                         ask=(0, "Which do you see?",
                              [("1", first.looks, ("shows", first.payload)),
                               ("2", second.looks, ("shows", second.payload)),
                               ("3", "something else", ("lit",)),
                               ("4", "dark", ("dark",))]))
        self.keep(rec)

    def lit_soak(self):
        pattern = self.form(P["white_blue"])
        minutes = self.opts["soak"]
        say("  A preview left up for %s, read every 30 s the way Home Assistant polls"
            % fmt_dur(minutes * 60))
        rec = self.new_record("soak", pattern)
        rec["minutes"] = minutes
        reply = self._send_and_watch(rec, pattern)
        if reply is not None:
            offsets = [1.0] + [30.0 * i for i in range(1, int(minutes * 2) + 1)]
            if self.watching and not self.human.gone:
                say("     It should keep showing %s. I'll ask once at the end." % pattern.looks)
            self.observe(rec, reply.done_at, offsets, ("pattern", pattern.payload),
                         ask=(len(offsets) - 1, "Do you still see %s?" % pattern.looks,
                              [("y", "yes", ("shows", pattern.payload)),
                               ("o", "no, something else", ("lit",)),
                               ("n", "dark", ("dark",))]))
        self.keep(rec)

    def lit_power_cycle(self):
        say("  %s" % cap(TESTS["power_cycle"][1]))
        pattern = self.form(P["white_blue"])
        rec = self.new_record("power_cycle", pattern)
        soak = next((r for r in self.records if r["test"] == "soak"), None)
        if soak is None or soak.get("outcome") != "held":
            # Show the test pattern, and make sure it is up before the cycle.
            shown = self.cloud.preview(pattern.payload, gap=READ_SPACING)
            rec["shown_code"] = shown.code
            self.clock.sleep(1.0)
            before = self.describe(self.read(), shown.done_at, ("pattern", pattern.payload))
            rec["before"] = before
            if before.get("match") is False and self.watching and not self.human.gone:
                # The report may not show previews at all: ask instead.
                rec["before_eyes"] = self.human.ask("Do you see %s?" % pattern.looks,
                                                    show_choices(pattern))
                if rec["before_eyes"] == "y":
                    before["match"] = None
            if shown.code not in (0, None) or before.get("match") is False:
                rec["skipped"] = "the test pattern did not show before the switch-off"
                self.note("The off-and-on test was skipped: %s." % rec["skipped"])
                self.keep(rec)
                return
            self.clock.sleep(2.0)
        # No request to report between the two: a controller that has not
        # been asked since it went off takes what it is sent at once.
        off = self.cloud.switch(SWITCH_OFF, gap=READ_SPACING)
        self.clock.sleep(6.0)
        on = self.cloud.switch(SWITCH_MANUAL)
        rec["codes"] = [off.code, on.code]
        target = ("pattern", pattern.payload)
        self.observe(rec, on.done_at, (REPORTS_ON_AFTER,), target)
        last = rec["obs"][-1]
        if last.get("ok") and last.get("switch") == SWITCH_OFF:
            # That power-on was let go by; send it again the way Home
            # Assistant does with nothing to show: twice, clear of the poll.
            rec["again"] = True
            self.wait_clearance()
            self.cloud.switch(SWITCH_MANUAL, gap=READ_SPACING)
            on = self.cloud.switch(SWITCH_MANUAL)
            self.observe(rec, on.done_at, (REPORTS_ON_AFTER,), target)
        mine = "'%s' or another of your saved effects" % self.S["name"] if self.S \
            else "one of your saved effects"
        if self.watching and not self.human.gone:
            rec["eyes"] = self.human.ask(
                "The lights were switched off and on again. What do you see?",
                [("1", "%s (the test pattern)" % pattern.looks, ("shows", pattern.payload)),
                 ("2", mine, ("shows_any_saved",)),
                 ("3", "something else", ("lit",)),
                 ("4", "dark", ("dark",))])
            self.journal.event("eyes", test="power_cycle", n=1, answer=rec["eyes"])
        self.keep(rec)

    # ----- part 2: from off ----------------------------------------------------- #

    def phase_off(self):
        plan = [s for s in PLAN_OFF[self.opts["depth"]]
                if self.S is not None or s not in NEEDS_SAVED]
        if self.S is None:
            self.note("The controller has no saved effect to show, so the sequences that show"
                      " one were left out.")
        say("")
        say("Part 2: from off (%d trials, about a minute each)" % len(plan))
        counts = {}
        for index, seq in enumerate(plan, 1):
            counts[seq] = counts.get(seq, 0) + 1
            self.run_trial(seq, counts[seq], index, len(plan))

    def run_trial(self, seq, n, index, total):
        pattern = self.form(P[SEQUENCE_PATTERNS[seq]]) if seq in SEQUENCE_PATTERNS else None
        say("  Trial %d of %d: %s" % (index, total, TESTS[seq][1]))
        rec = self.new_record(seq, pattern, n)
        if not self.bring_on(self.S, "before a trial"):
            raise Abort("The controller stopped coming on between trials. Is Home Assistant's"
                        " Trimlight integration still enabled, or the Trimlight app open?")
        self.go_off_polled(rec)
        t_ref = self.send_steps(SEQUENCES[seq], rec, pattern)
        if pattern is not None:
            target = ("pattern", pattern.payload)
            ask = (1, "Do you see %s?" % pattern.looks, show_choices(pattern))
        else:
            target = ("saved", self.S)
            ask = (1, "Do you see your effect '%s'?" % self.S["name"], saved_choices(self.S))
        self.observe(rec, t_ref, OBS_FROM_OFF, target, ask=ask)
        self.keep(rec)

    def send_steps(self, steps, rec, pattern):
        """Send a trial's commands, spaced as the integration spaces them."""
        sent = []
        first = last = None
        for step in steps:
            op = step[0]
            if op == "wait":
                self.clock.sleep(step[1])
                sent.append({"op": "wait", "s": step[1]})
                continue
            gap = READ_SPACING if last is None else SPACING
            if op == "on":
                reply = self.cloud.switch(SWITCH_MANUAL, gap=gap)
            elif op == "view":
                reply = self.cloud.view(self.S["id"], gap=gap)
            else:
                reply = self.cloud.preview(pattern.payload, gap=gap)
            if first is None:
                first = reply
                if self.last_notify is not None:
                    rec["clear"] = round(reply.sent_at - self.last_notify, 2)
            sent.append({"op": op, "t": round(reply.sent_at - first.sent_at, 2),
                         "code": reply.code, "ms": reply.ms, "tries": reply.attempts,
                         "err": reply.problem()})
            last = reply
        rec["steps"] = sent
        return last.done_at if last is not None else self.clock.now()

    # ----- part 3: the timer ---------------------------------------------------- #

    def phase_timer(self):
        say("")
        say("Part 3: a preview while the controller is on its own timer")
        pattern = self.form(P["cyan_magenta"])
        rec = self.new_record("timer", pattern)
        if not self.bring_on(self.S, "timer test"):
            raise Abort("The controller did not come on for the timer test.")
        reply = self.cloud.switch(SWITCH_TIMER, gap=READ_SPACING)
        rec["timer_code"] = reply.code
        self.clock.sleep(REPORTS_ON_AFTER)
        rd = self.read_ok()
        rec["before"] = self.describe(rd, reply.done_at, None)
        rec["schedule_on"] = schedule_says_on(self.detail, self.local_now())
        if self.watching and not self.human.gone:
            rec["before_eyes"] = self.human.ask(
                "The controller is on its own timer now. Are the lights lit or dark?",
                [("l", "lit", ("lit",)), ("d", "dark", ("dark",))])
        self.wait_clearance()
        # Twice: if the timer has the lights off, the controller may let the
        # first command after a request to report go by, as when it is off.
        one = self.cloud.preview(pattern.payload, gap=READ_SPACING)
        two = self.cloud.preview(pattern.payload)
        rec.update(codes=[one.code, two.code], code=two.code, desc=two.desc, err=two.error)
        if one.code not in (0, None) and two.code not in (0, None):
            rec["rejected"] = True
        else:
            self.observe(rec, two.done_at, OBS_FROM_OFF, ("pattern", pattern.payload),
                         ask=(1, "Do you see %s?" % pattern.looks, show_choices(pattern)))
        self.keep(rec)

    # ----- the whole run ---------------------------------------------------------- #

    def run(self):
        self.started = self.clock.now()
        self.phase_lit()
        if self.form_used is None:
            return
        if not self.opts["lit_only"]:
            self.phase_off()
        if self.opts["timer"]:
            self.phase_timer()

    def restore(self):
        """Put back the switch state and the effect the controller started with."""
        start = self.start
        if start is None or not self.cloud.changed:
            return None
        say("")
        say("Putting the controller back the way it was...")
        rec = {"at": self.journal.stamp(), "switch_wanted": start["switch"]}
        effect = self.effect_by_id(start.get("effect_id"))
        if effect is None and start.get("candidates"):
            effect = self.effect_by_id(start["candidates"][0])
        replay = None
        if effect is None and start.get("current") and self.form_used is not None:
            replay = payload_from(start["current"])
            if replay is not None and replay.get("category") == 1:
                if self.form_used == "builtin":
                    replay = None  # custom previews did not show
                elif self.form_used == "padded":
                    replay = pad_payload(replay)
        shown = effect or self.S
        rec["effect"] = shown.get("name") if shown else None
        lit = self.bring_on(shown, "restore")
        if replay is not None:
            rec["replayed_code"] = self.cloud.preview(replay, gap=READ_SPACING).code
            self.clock.sleep(3.0)
        wanted = start["switch"]
        for attempt in (1, 2):
            if wanted == SWITCH_TIMER:
                self.cloud.switch(SWITCH_TIMER, gap=READ_SPACING)
            elif wanted == SWITCH_OFF:
                self.clock.sleep(2.0)
                self.cloud.switch(SWITCH_OFF, gap=READ_SPACING)
            self.clock.sleep(REPORTS_ON_AFTER)
            rd = self.read()
            rec["switch_now"] = rd["switch"]
            if not rd["ok"] or wanted is None or rd["switch"] == wanted:
                break
            if attempt == 1:
                self.anomaly("restore_retry", switch=rd["switch"], wanted=wanted)
                lit = self.bring_on(shown, "restore") if wanted == SWITCH_MANUAL else lit
                self.wait_clearance()
        rec["ok"] = bool(lit and rd["ok"] and (wanted is None or rd["switch"] == wanted))
        self.meta["restore"] = rec
        self.save_meta()
        if rec["ok"]:
            say("  Done: %s%s." % (SWITCH_NAMES.get(wanted, "as found"),
                                   ", showing '%s'" % rec["effect"]
                                   if rec["effect"] and wanted == SWITCH_MANUAL else ""))
        else:
            say("  ! Could not confirm it is back as found (it reports %s). Set it in the"
                " Trimlight app: %s%s." % (
                    SWITCH_NAMES.get(rd["switch"], "nothing"),
                    SWITCH_NAMES.get(wanted, "?"),
                    ", showing '%s'" % rec["effect"] if rec["effect"] else ""))
        return rec


# --------------------------------------------------------------------------- #
# From readings to answers                                                     #
# --------------------------------------------------------------------------- #


def _final(rec):
    good = [o for o in rec.get("obs") or [] if o.get("ok")]
    return good[-1] if good else None


def judge(rec):
    """Boil one test down to what happened, as seen and as reported.

    Sets ``seen`` (from the person's answer), ``reported`` (from the
    controller's last reading), ``outcome`` (seen, else reported), ``ok``
    (whether that is what the test hoped for; None when it cannot be told)
    and ``disagree``.
    """
    test, eyes = rec["test"], rec.get("eyes")
    final = _final(rec)
    seen = reported = None
    if rec.get("rejected"):
        rec.update(seen=None, reported="refused", outcome="refused", ok=False, disagree=False)
        return rec
    if test == "brightness":
        if final is not None and final.get("match"):
            reported = "dimmer" if final.get("bright") == 40 else "not dimmer"
        seen = {"y": "dimmer", "n": "not dimmer"}.get(eyes)
        want = "dimmer"
    elif test == "back_to_back":
        if final is not None:
            if final.get("switch") == SWITCH_OFF:
                reported = "dark"
            elif final.get("match"):
                reported = "second"
            elif final.get("match_first"):
                reported = "first"
            elif final.get("match") is False:
                reported = "other"
        seen = {"1": "first", "2": "second", "3": "other", "4": "dark"}.get(eyes)
        want = "second"
    elif test == "soak":
        readings = [o for o in rec.get("obs") or [] if o.get("ok")]
        if readings and readings[0].get("match") is False:
            reported = "never"
        elif readings:
            changed = next((o for o in readings if o.get("match") is False), None)
            rec["changed_at"] = changed["t"] if changed else None
            rec["changed_to"] = (changed.get("saved") or changed.get("id")) if changed else None
            if changed is None and any(o.get("match") for o in readings):
                reported = "held"
            elif changed is not None:
                reported = "changed"
        seen = {"y": "held", "o": "changed", "n": "dark"}.get(eyes)
        want = "held"
    elif test == "power_cycle":
        if final is not None:
            if final.get("switch") == SWITCH_OFF:
                reported = "dark"
            elif final.get("match"):
                reported = "pattern"
            elif final.get("saved"):
                reported = "saved"
            elif final.get("match") is False:
                reported = "other"
        seen = {"1": "pattern", "2": "saved", "3": "other", "4": "dark"}.get(eyes)
        want = None  # there is no right answer here, only a fact to note
    else:
        if final is not None:
            if final.get("switch") == SWITCH_OFF:
                reported = "dark"
            elif final.get("match"):
                reported = "pattern"
            elif final.get("match") is False:
                reported = "other"
        seen = {"y": "pattern", "o": "other", "n": "dark"}.get(eyes)
        want = "pattern"
        if test == "timer":
            rec["kept_timer"] = None if final is None else final.get("switch") == SWITCH_TIMER
            rec["switch_after"] = None if final is None else final.get("switch")
            if reported == "dark":
                reported = None  # in timer mode the report cannot say lit or dark
    outcome = seen or reported
    # Whether the person and the report say different things; for the soak,
    # "changed", "dark" and "never showed" all mean "not showing it now".
    gist = {"never": "changed", "dark": "changed"} if test == "soak" else {}
    rec.update(seen=seen, reported=reported, outcome=outcome,
               ok=None if outcome in (None, "never") or want is None else outcome == want,
               disagree=bool(seen and reported
                             and gist.get(seen, seen) != gist.get(reported, reported)))
    return rec


OUTCOME_WORDS = {
    "pattern": "showed it", "other": "lit, but showed something else", "dark": "dark",
    "refused": "refused by the cloud", "dimmer": "turned dimmer", "not dimmer": "did not dim",
    "second": "the second one showed", "first": "only the first one showed",
    "held": "stayed up", "changed": "changed by itself", "saved": "came back with a saved effect",
    "never": "never showed",
}


def outcome_text(rec):
    test = rec["test"]
    if rec.get("outcome") == "refused":
        return "refused by the cloud: %s" % (rec.get("err") or "error %s (%s)" % (
            rec.get("code"), rec.get("desc") or "no description"))
    words = {"pattern": "came back with the test pattern"} if test == "power_cycle" else {}
    bits = []
    if rec.get("reported"):
        bits.append("the controller reports: %s" % words.get(
            rec["reported"], OUTCOME_WORDS.get(rec["reported"], rec["reported"])))
    else:
        bits.append("the controller's report can't tell")
    if rec.get("seen"):
        bits.append("you saw: %s" % words.get(rec["seen"],
                                              OUTCOME_WORDS.get(rec["seen"], rec["seen"])))
    if test == "timer" and rec.get("switch_after") is not None:
        bits.append("switch state after: %s" % SWITCH_NAMES.get(rec["switch_after"],
                                                                rec["switch_after"]))
    if rec.get("disagree"):
        bits.append("(!) you and the report disagree")
    return "; ".join(bits)


def _tally(recs):
    judged = [r for r in recs if r.get("ok") is not None]
    return sum(1 for r in judged if r["ok"]), len(judged), len(recs) - len(judged)


def _grade(k, n):
    if n == 0:
        return "UNKNOWN"
    if k == n:
        return "YES"
    return "NO" if k == 0 else "SOMETIMES"


def _evidence(recs, want="pattern"):
    k, n, unknown = _tally(recs)
    if not recs:
        return "not tried"
    parts = ["%d of %d" % (k, n)]
    seen = [r for r in recs if r.get("seen")]
    if seen:
        parts.append("seen by you %d of %d" % (sum(1 for r in seen if r["seen"] == want),
                                               len(seen)))
    reported = [r for r in recs if r.get("reported") and r["reported"] != "refused"]
    if reported:
        parts.append("reported by the controller %d of %d" % (
            sum(1 for r in reported if r["reported"] == want), len(reported)))
    refused = [r for r in recs if r.get("rejected")]
    if refused:
        parts.append("refused by the cloud %d time%s (%s)" % (
            len(refused), "" if len(refused) == 1 else "s",
            ", ".join(sorted({str(r.get("err") or r.get("code")) for r in refused}))))
    if unknown:
        parts.append("%d could not be told" % unknown)
    disagree = sum(1 for r in recs if r.get("disagree"))
    if disagree:
        parts.append("you and the report disagreed %d time%s" % (
            disagree, "" if disagree == 1 else "s"))
    return "; ".join(parts)


def _frac(answer):
    return "%s of %s" % (answer.get("k"), answer.get("n"))


def analyze(meta, records):
    """Answers, with their evidence, and what they mean for show_pattern."""
    records = [judge(dict(r)) for r in records]

    def of(*tests):
        return [r for r in records if r.get("test") in tests]

    answers = {}

    def add(key, question, recs=None, grade=None, why=None, want="pattern"):
        k, n, _ = _tally(recs or [])
        if grade is None:
            grade = _grade(k, n) if recs else "NOT TRIED"
        answers[key] = {"q": question, "a": grade, "why": why or _evidence(recs or [], want),
                        "k": k, "n": n}

    add("custom", "A preview of a custom pattern shows on a lit controller", of(*CUSTOM_TESTS))
    add("builtin", "A preview of a built-in effect shows on a lit controller", of(*BUILTIN_TESTS))

    previews = [r for r in records if r.get("part") in ("lit", "timer")
                and r["test"] not in ("power_cycle",)]
    matched = [o for r in previews for o in r.get("obs") or [] if o.get("ok") and o.get("match")]
    ids = {}
    for o in matched:
        ids[str(o.get("id"))] = ids.get(str(o.get("id")), 0) + 1
    if not matched:
        add("id", "The controller reports a running preview with effect id -1", grade="UNKNOWN",
            why="no reading showed a preview")
    else:
        minus = ids.get("-1", 0)
        add("id", "The controller reports a running preview with effect id -1",
            grade="YES" if minus == len(matched) else "NO" if not minus else "SOMETIMES",
            why="ids reported while a preview showed: %s" % ", ".join(
                "%s (%d)" % (key, count) for key, count in sorted(ids.items())))
    answers["id"]["ids"] = ids

    echo_bad = []
    for r in previews:
        sent = r.get("sent") or {}
        fields = ["speed", "brightness"]
        if sent.get("category") == 0:
            fields += ["pixelLen", "reverse"]
        for o in r.get("obs") or []:
            if not (o.get("ok") and o.get("match") and r["test"] != "back_to_back"):
                continue
            cur = o.get("cur") or {}
            wrong = ["%s sent %s, reported %s" % (f, sent.get(f), cur.get(f))
                     for f in fields if cur.get(f) != sent.get(f)]
            if wrong:
                echo_bad.append("%s: %s" % (r["test"], ", ".join(wrong)))
    question = "The report carries the speed, brightness, pixelLen and reverse that were sent"
    if matched:
        add("echo", question, grade="NO" if echo_bad else "YES",
            why="; ".join(sorted(set(echo_bad))[:4]) if echo_bad else
            "matched in every reading that showed a preview (%d)" % len(matched))
    else:
        add("echo", question, grade="UNKNOWN", why="no reading showed a preview")

    # How saved effects are reported, for comparison with the preview ids.
    saved_ids = {}
    for r in records:
        for o in r.get("obs") or []:
            if o.get("ok") and o.get("saved") and (r["test"] == "control" or not o.get("match")):
                saved_ids[str(o.get("id"))] = saved_ids.get(str(o.get("id")), 0) + 1
    start = meta.get("start") or {}
    if start.get("effect_name"):
        key = str((start.get("current") or {}).get("id"))
        saved_ids[key] = saved_ids.get(key, 0) + 1
    answers["id"]["saved_ids"] = saved_ids
    if saved_ids:
        answers["id"]["why"] += "; ids reported while a saved effect showed: %s" % ", ".join(
            "%s (%d)" % (key, count) for key, count in sorted(saved_ids.items()))

    listed = meta.get("effects_after")
    if listed is None:
        add("unsaved", "Previews leave the saved effects as they were")
    else:
        before = sorted(e.get("id") for e in meta.get("effects") or [])
        add("unsaved", "Previews leave the saved effects as they were",
            grade="YES" if sorted(listed) == before else "NO",
            why="%d saved effects before the run and %d after%s" % (
                len(before), len(listed), "" if sorted(listed) == before else
                " (ids before %s, after %s)" % (before, sorted(listed))))

    # Times the person saw a preview: the control trials show a saved effect.
    both = [r for r in records if r.get("seen") == "pattern" and r["test"] != "control"]
    question = "When a preview shows, the controller's report says so"
    if both:
        k = sum(1 for r in both if r.get("reported") == "pattern")
        add("reports", question, grade=_grade(k, len(both)),
            why="%d of the %d times you saw the test pattern" % (k, len(both)))
        answers["reports"].update(k=k, n=len(both))
    else:
        add("reports", question, grade="UNKNOWN",
            why="nobody watching, so the reports could not be checked against the lights")

    add("brightness", "The brightness sent with a preview is applied", of("brightness"),
        want="dimmer")
    customs = of(*CUSTOM_TESTS)
    short = [r for r in customs
             if len((r.get("sent") or {}).get("pixels") or []) < MAX_PIXEL_ENTRIES]
    add("compact", "A pixel list with only the colours used is taken", short)
    add("padded", "A pixel list padded to 30 entries is taken",
        [r for r in customs if r not in short])
    add("thirty", "A pattern with 30 colours shows", of("thirty"))

    cat2 = of("category2")
    if not cat2:
        add("category2", "The cloud refuses category 2 (the docs' example numbering)")
    elif cat2[0].get("rejected"):
        add("category2", "The cloud refuses category 2 (the docs' example numbering)",
            grade="YES", why="refused: %s" % (cat2[0].get("err") or "error %s (%s)" % (
                cat2[0].get("code"), cat2[0].get("desc"))))
    else:
        add("category2", "The cloud refuses category 2 (the docs' example numbering)",
            grade="NO", why="taken (code %s); the pattern %s" % (
                cat2[0].get("code"), OUTCOME_WORDS.get(cat2[0].get("outcome"), "could not be"
                                                       " told apart")))

    add("back_to_back", "Of two previews 0.3 s apart, the second one shows",
        of("back_to_back"), want="second")

    soak = of("soak")
    if soak:
        rec = soak[0]
        minutes = rec.get("minutes")
        if rec.get("ok"):
            why = "still showing after %s of polling every 30 s" % fmt_dur((minutes or 0) * 60)
        elif rec.get("outcome") == "never":
            why = "the preview never showed, so how long one stays could not be told"
        elif rec.get("outcome") == "changed":
            why = "changed by itself after about %s (to %s)" % (
                fmt_dur(rec.get("changed_at") or 0), rec.get("changed_to") or "something else")
        else:
            why = _evidence(soak, "held")
        add("soak", "A preview stays up while the controller is polled every 30 s", soak,
            why=why, want="held")
    else:
        add("soak", "A preview stays up while the controller is polled every 30 s")

    cycle = of("power_cycle")
    if cycle and cycle[0].get("outcome"):
        rec = cycle[0]
        final = _final(rec) or {}
        what = {"pattern": "the test pattern (the preview)",
                "saved": "a saved effect%s" % (" ('%s')" % final["saved"]
                                               if final.get("saved") else ""),
                "other": "something else", "dark": "nothing: it stayed dark"}[rec["outcome"]]
        why = "it came back with %s%s%s" % (
            what, "; it needed a second power-on" if rec.get("again") else "",
            "; you and the report disagree" if rec.get("disagree") else "")
        add("power_cycle", "Switched off and on again, the controller brings the preview back",
            grade={"pattern": "YES", "saved": "NO", "other": "NO", "dark": "UNKNOWN"}[
                rec["outcome"]], why=why)
    else:
        add("power_cycle", "Switched off and on again, the controller brings the preview back",
            grade="UNKNOWN" if cycle else "NOT TRIED",
            why=(cycle[0].get("skipped") or "could not be told") if cycle else None)

    for test in OFF_TESTS:
        add(test, "From off: %s" % TESTS[test][1], of(test))

    timer = of("timer")
    if timer:
        rec = timer[0]
        kept = rec.get("kept_timer")
        before = {"l": "lit", "d": "dark"}.get(rec.get("before_eyes"))
        context = "the timer had the lights %s" % (
            before or {True: "on (by its schedule)", False: "off (by its schedule)"}.get(
                rec.get("schedule_on"), "in a state that could not be told"))
        add("timer_kept", "A preview leaves the controller on its timer",
            grade="UNKNOWN" if kept is None else "YES" if kept else "NO",
            why="switch state after the preview: %s; %s" % (
                SWITCH_NAMES.get(rec.get("switch_after"), rec.get("switch_after")), context))
        add("timer_shown", "A preview shows while the controller is on its timer", timer,
            why=_evidence(timer) + "; " + context)
        answers["timer_kept"]["lit"] = {"lit": True, "dark": False}.get(
            before, rec.get("schedule_on"))
    else:
        add("timer_kept", "A preview leaves the controller on its timer")
        add("timer_shown", "A preview shows while the controller is on its timer")

    advice = _advise(meta, answers)
    bottom = _bottom_line(meta, answers)
    return {"answers": answers, "advice": advice, "bottom": bottom, "records": records}


def _advise(meta, a):
    out = []
    saved = meta.get("S")
    custom, builtin = a["custom"]["a"], a["builtin"]["a"]
    if custom == "NO" and builtin != "YES":
        out.append("Don't build show_pattern on effect/preview for this controller: no custom"
                   " pattern showed (%s), although the cloud answered 'success'. Home Assistant"
                   " could not have told either." % a["custom"]["why"])
        return out
    if custom == "NO":
        out.append("Custom patterns did not show (%s), but built-in effects did (%s):"
                   " show_pattern could offer built-in effects only. The rest of the run used"
                   " built-in effects, so what follows is about those." % (
                       a["custom"]["why"], _frac(a["builtin"])))
    elif a["compact"]["a"] == "NO" and a["padded"]["a"] == "YES":
        out.append("Build it, always padding the pixel list to 30 entries: padded custom"
                   " patterns showed every time (%s), a short list never did (%s)." % (
                       _frac(a["padded"]), a["compact"]["why"]))
    elif custom == "SOMETIMES":
        out.append("Custom patterns showed only some of the time on a lit controller (%s)."
                   " Find out why before building on previews." % a["custom"]["why"])
    elif custom == "YES":
        out.append("Build it: custom patterns showed every time on a lit controller (%s)."
                   % _frac(a["custom"]))
    else:
        out.append("Whether custom patterns show could not be told (no one watching, and the"
                   " controller's reports did not say). Run it again while watching.")
    if builtin == "YES" and custom != "NO":
        out.append("Include the built-in effects (the `builtin` option, modes 0 to 179):"
                   " they showed too (%s)." % _frac(a["builtin"]))
    elif builtin in ("NO", "SOMETIMES"):
        out.append("Leave the `builtin` option out, or mark it experimental: built-in effects"
                   " showed %s." % a["builtin"]["why"])
    if a["compact"]["a"] == "YES":
        out.append("Send only the colours in use: a short pixel list was taken, so padding it"
                   " to 30 entries is not needed.")
    if a["thirty"]["a"] == "YES":
        out.append("Allow up to 30 colours: a pattern with 30 showed (%s)." % _frac(a["thirty"]))
    elif a["thirty"]["a"] in ("NO", "SOMETIMES"):
        out.append("A pattern with 30 colours did not show (%s): find the real limit before"
                   " allowing 30." % a["thirty"]["why"])
    if a["category2"]["a"] == "YES":
        out.append("Send category 0 or 1 only: the cloud refuses the numbering in the docs'"
                   " examples (%s)." % a["category2"]["why"])
    elif a["category2"]["a"] == "NO":
        out.append("The cloud took category 2 for a custom pattern (%s); send 1 all the same,"
                   " as the saves do." % a["category2"]["why"])
    if a["brightness"]["a"] == "YES":
        out.append("Send the brightness in the preview itself. Re-sending the last pattern"
                   " with a new brightness can also serve the brightness slider after a"
                   " show_pattern.")
    elif a["brightness"]["a"] == "NO":
        out.append("The brightness sent with a preview was not applied (%s): don't offer one,"
                   " or set it another way." % a["brightness"]["why"])
    if a["reports"]["a"] in ("NO", "SOMETIMES"):
        out.append("The controller's report did not always show a running preview (%s): Home"
                   " Assistant could not confirm a show_pattern from its poll, and would take"
                   " the effect the report names for what is showing." % a["reports"]["why"])
    ids, saved_ids = a["id"].get("ids") or {}, a["id"].get("saved_ids") or {}
    if a["id"]["a"] == "YES":
        out.append("While a preview runs the controller reports effect id -1, so Home Assistant"
                   " can tell 'showing a pattern' apart from a saved effect (and should show no"
                   " effect name for it).")
    elif a["id"]["a"] in ("NO", "SOMETIMES") and set(ids) == {"None"}:
        out.append("The controller reports no effect id while a preview runs%s, so a preview"
                   " can only be told from a saved effect by its content, the way the"
                   " integration already matches saved effects." % (
                       ", nor for saved effects" if set(saved_ids) == {"None"} else ""))
    elif a["id"]["a"] in ("NO", "SOMETIMES"):
        out.append("A running preview was not always reported with id -1 (%s): recognise it"
                   " by its content instead." % a["id"]["why"])
    if a["echo"]["a"] == "NO":
        out.append("The report does not echo what was sent (%s): don't read the brightness or"
                   " speed back from it after a preview." % a["echo"]["why"])

    control = a["control"]
    if control["a"] in ("NO", "SOMETIMES"):
        out.append("Treat the results from off with suspicion: the control sequence, the"
                   " turn-on Home Assistant sends today, lit the strip only %s. Something else"
                   " was probably talking to the controller (Home Assistant's polling, the"
                   " Trimlight app)." % _frac(control))
    # In order of preference, with why each would be the one to use.
    order = (
        ("on_preview", "it is two commands, and the strip comes on with the pattern"),
        ("on_preview_again", "it needs no saved effect, and no saved effect shows for 7 s"
                             " before the pattern"),
        ("wake_preview", "it is the order Home Assistant already uses for colours; the saved"
                         " effect%s shows for about 7 s before the pattern" % (
                             " ('%s')" % saved if saved else "")),
        ("on_on_preview", "it needs no saved effect; the last effect shows for about 7 s"
                          " before the pattern"),
    )
    working = [(key, why) for key, why in order if a[key]["a"] == "YES"]
    shaky = [key for key, _ in order if a[key]["a"] in ("NO", "SOMETIMES")]
    if working:
        best, why = working[0]
        out.append("From off, send: %s. It lit the strip with the pattern %s; of the sequences"
                   " that did so every time, it is the one to use because %s." % (
                       TESTS[best][1], _frac(a[best]), why))
        if len(working) > 1:
            out.append("Also lit it with the pattern every time from off: %s." % "; ".join(
                "%s (%s)" % (TESTS[key][1], _frac(a[key])) for key, _ in working[1:]))
    elif any(a[key]["n"] for key, _ in order):
        out.append("From off, no sequence lit the strip with the pattern every time: look at"
                   " the trials below before choosing one.")
    if shaky:
        out.append("Did not light it with the pattern every time from off: %s." % "; ".join(
            "%s (%s)" % (TESTS[key][1], a[key]["why"]) for key in shaky))

    if a["back_to_back"]["a"] == "YES":
        out.append("Back-to-back calls are fine: of two previews 0.3 s apart the second showed"
                   " (%s), so the client's own spacing is enough." % _frac(a["back_to_back"]))
    elif a["back_to_back"]["a"] in ("NO", "SOMETIMES"):
        out.append("Space show_pattern calls out: of two previews 0.3 s apart, the second was"
                   " lost (%s)." % a["back_to_back"]["why"])
    if a["soak"]["a"] == "YES":
        out.append("A preview stays until something replaces it (%s): no need to re-send it."
                   % a["soak"]["why"])
    elif a["soak"]["a"] == "NO":
        out.append("A preview does not stay up (%s): show_pattern would have to re-send it, or"
                   " only suits short shows." % a["soak"]["why"])
    if a["power_cycle"]["a"] == "YES":
        out.append("Switched off and on, the controller brings the preview back by itself.")
    elif a["power_cycle"]["a"] == "NO":
        out.append("Switched off and on, the controller does not bring the preview back (%s)."
                   " To have a later turn-on show the pattern again, Home Assistant must"
                   " remember it and send it again." % a["power_cycle"]["why"])
    kept, shown = a["timer_kept"], a["timer_shown"]
    timer_lit = kept.get("lit")
    state = {True: "on", False: "off"}.get(timer_lit, "as they were")
    if kept["a"] == "YES" and shown["a"] == "YES":
        out.append("While the timer has the lights %s, a preview shows and leaves the"
                   " controller on its timer: show_pattern could send the preview alone then,"
                   " and the schedule would carry on afterwards. Only that timer state was"
                   " tried." % state)
    elif kept["a"] == "YES" and shown["a"] in ("NO", "SOMETIMES"):
        out.append("While the timer has the lights %s, a preview leaves the controller on its"
                   " timer but does not show: show_pattern has to switch it to manual first,"
                   " as any turn-on does." % state)
    elif kept["a"] == "NO":
        out.append("A preview takes the controller off its timer (%s): show_pattern ends the"
                   " schedule whatever it does, as turn-ons already do." % kept["why"])
    return out


def _bottom_line(meta, a):
    out = []
    fw = (meta.get("device") or {}).get("fw") or "unknown firmware"
    custom, builtin = a["custom"], a["builtin"]
    if a["compact"]["a"] == "NO" and a["padded"]["a"] == "YES":
        out.append("Previews work on this controller (%s) when the pixel list is padded to 30"
                   " entries (%s); a short list never showed. Built-in effects: %s." % (
                       fw, _frac(a["padded"]), builtin["why"]))
    elif custom["a"] == "NO" and builtin["a"] == "YES":
        out.append("Only built-in effects showed on this controller (%s): built-in %s, custom"
                   " %s." % (fw, _frac(builtin), _frac(custom)))
    elif custom["a"] == "YES" and builtin["a"] == "YES":
        out.append("Previews work on this controller (%s): custom patterns %s, built-in effects"
                   " %s." % (fw, _frac(custom), _frac(builtin)))
    elif custom["a"] in ("YES", "SOMETIMES"):
        out.append("Custom patterns showed %s on this controller (%s); built-in effects: %s."
                   % (_frac(custom), fw, builtin["why"]))
    elif custom["a"] == "NO":
        out.append("Previews do not work on this controller (%s): %s." % (fw, custom["why"]))
    else:
        out.append("Whether previews work could not be told: %s." % custom["why"])
    ranked = [key for key in ("on_preview", "on_preview_again", "wake_preview", "on_on_preview")
              if a[key]["a"] == "YES"]
    tried = [key for key in OFF_TESTS if key != "control" and a[key]["n"]]
    if ranked:
        out.append("From off, '%s' lit the strip with the pattern %s." % (
            TESTS[ranked[0]][1], _frac(a[ranked[0]])))
    elif tried:
        out.append("From off, no sequence lit the strip with the pattern every time: %s." % (
            "; ".join("%s: %s" % (TESTS[key][1], _frac(a[key])) for key in tried)))
    if a["reports"]["a"] in ("NO", "SOMETIMES"):
        out.append("The controller's report showed the preview only %s you saw it." % (
            "%d of the %d times" % (a["reports"]["k"], a["reports"]["n"])))
    if a["soak"]["a"] in ("YES", "NO"):
        out.append("Left up: %s." % a["soak"]["why"])
    if a["power_cycle"]["a"] in ("YES", "NO"):
        out.append("Off and on again: %s." % a["power_cycle"]["why"])
    if a["timer_kept"]["a"] in ("YES", "NO"):
        out.append("Timer: %s." % a["timer_kept"]["why"])
    return out


# --------------------------------------------------------------------------- #
# The report                                                                   #
# --------------------------------------------------------------------------- #


def _md(text):
    return str(text).replace("|", "\\|").replace("\n", " ")


def _reading(o):
    if not o:
        return "no reading"
    if not o.get("ok"):
        return "no reading (%s)" % o.get("err")
    switch = SWITCH_NAMES.get(o.get("switch"), "switch %s" % o.get("switch"))
    if o.get("switch") == SWITCH_OFF:
        return "off"
    if o.get("match"):
        what = "the pattern sent"
    elif o.get("match_first"):
        what = "the first pattern"
    elif o.get("saved"):
        what = "'%s'" % o["saved"]
    elif o.get("cur"):
        what = "something else"
    else:
        what = "no effect"
    return "%s, %s (id %s, brightness %s)" % (switch, what, o.get("id"), o.get("bright"))


def write_report(run_dir, meta, result):
    answers, records = result["answers"], result["records"]
    dev = meta.get("device") or {}
    lines = []
    add = lines.append
    add("# Trimlight preview probe: %s" % _md(dev.get("name") or "controller"))
    add("")
    add("%s · probe %s · firmware %s · %d saved effects · %s · watched: %s" % (
        meta.get("started_at", "?")[:16].replace("T", " "), meta.get("version"),
        dev.get("fw") or "unknown", len(meta.get("effects") or []),
        fmt_dur(meta.get("duration") or 0), "yes" if meta.get("watching") else "no"))
    if meta.get("stopped"):
        add("")
        add("**Stopped early: %s** Everything below covers what ran until then."
            % _md(meta["stopped"]))
    add("")
    add("## Bottom line")
    add("")
    for item in result["bottom"] or ["Nothing to report yet."]:
        add("- " + item)
    add("")
    add("## What this means for show_pattern")
    add("")
    for item in result["advice"] or ["Nothing to recommend yet."]:
        add("- " + item)
    add("")
    add("## Answers")
    add("")
    add("| Question | Answer | Evidence |")
    add("|---|---|---|")
    for item in answers.values():
        add("| %s | **%s** | %s |" % (_md(item["q"]), item["a"], _md(item["why"])))
    add("")

    lit = [r for r in records if r.get("part") == "lit"]
    if lit:
        add("## Previews on a lit controller")
        add("")
        add("Each preview was read back %s s after the cloud answered it (timed from when the"
            " controller was asked to report)." % " and ".join("%g" % o for o in OBS_LIT))
        add("")
        add("| Test | Sent | Cloud | Controller reported | You saw | Outcome |")
        add("|---|---|---|---|---|---|")
        for r in lit:
            add("| %s | %s | %s | %s | %s | %s |" % (
                _md(TESTS[r["test"]][1]), _md(describe_payload(r.get("sent"))),
                _md(_cloud_text(r)), _md(_reading(_final(r))),
                _md(r.get("seen") or "-"), _md(OUTCOME_WORDS.get(r.get("outcome"),
                                                                  r.get("outcome") or "?"))))
        soak = next((r for r in lit if r["test"] == "soak"), None)
        if soak and soak.get("obs"):
            add("")
            add("Soak readings (seconds after the preview: what the controller reported):"
                " %s." % ", ".join("%s s: %s" % (o.get("t"), "it" if o.get("match") else
                                                  "off" if o.get("switch") == SWITCH_OFF else
                                                  "other" if o.get("ok") else "no reading")
                                   for o in soak["obs"]))
        add("")

    off = [r for r in records if r.get("part") == "off"]
    if off:
        add("## From off")
        add("")
        add("Each trial: the strip brought on showing %s, switched off for %d s, asked to"
            " report once (as Home Assistant's poll does), and the commands sent %d s after"
            " that, the distance Home Assistant 1.4.1 keeps. Read back %s s after the last"
            " command. A controller that has just come on reports itself off for several"
            " seconds more, so the last reading decides." % (
                "'%s'" % _md(meta["S"]) if meta.get("S") else "what it last showed",
                OFF_DWELL, CLEARANCE, ", ".join("%g" % o for o in OBS_FROM_OFF)))
        add("")
        add("| Commands | Lit with what was sent | Lit, something else | Dark | Couldn't tell |")
        add("|---|---|---|---|---|")
        for test in OFF_TESTS:
            recs = [r for r in off if r["test"] == test]
            if recs:
                add("| %s | %d | %d | %d | %d |" % (
                    _md(TESTS[test][1]),
                    sum(1 for r in recs if r.get("outcome") == "pattern"),
                    sum(1 for r in recs if r.get("outcome") == "other"),
                    sum(1 for r in recs if r.get("outcome") == "dark"),
                    sum(1 for r in recs if r.get("outcome") in (None, "refused"))))
        add("")
        for r in off:
            steps = ", ".join(
                "wait %gs" % s["s"] if s["op"] == "wait" else "%s at %ss (%s)" % (
                    s["op"], s.get("t"), "ok" if s.get("code") == 0 else s.get("err"))
                for s in r.get("steps") or [])
            add("- %s #%d (%s): %s. Sent %s s after the poll: %s. Readings: %s." % (
                _md(TESTS[r["test"]][1]), r["n"], r.get("at", "")[11:19],
                OUTCOME_WORDS.get(r.get("outcome"), r.get("outcome") or "could not be told"),
                r.get("clear"), steps, "; ".join(
                    "%s s: %s" % (o.get("t"), _reading(o)) for o in r.get("obs") or [])
                + ("; you saw: %s" % r["seen"] if r.get("seen") else "")))
        add("")

    timer = [r for r in records if r.get("part") == "timer"]
    if timer:
        r = timer[0]
        add("## Timer mode")
        add("")
        add("- Before the preview: %s; by its schedule the lights %s; you saw them %s." % (
            _reading(r.get("before")),
            {True: "were on", False: "were off"}.get(r.get("schedule_on"), "could not be told"),
            {"l": "lit", "d": "dark"}.get(r.get("before_eyes"), "-")))
        add("- After the preview (sent twice, %s): %s. %s." % (
            ", ".join(str(c) for c in r.get("codes") or []), "; ".join(
                "%s s: %s" % (o.get("t"), _reading(o)) for o in r.get("obs") or []),
            outcome_text(r)))
        add("")

    seen_payloads, examples = set(), []
    for r in records:
        for o in r.get("obs") or []:
            if o.get("ok") and o.get("match") and o.get("cur"):
                key = jdump(o["cur"])
                if key not in seen_payloads and len(examples) < 6:
                    seen_payloads.add(key)
                    examples.append((r["test"], o["cur"]))
    if examples:
        add("## What the controller reported during previews")
        add("")
        add("`currentEffect` as the device detail returned it while a preview was showing, for"
            " use as test fixtures.")
        add("")
        for test, cur in examples:
            add("%s:" % _md(TESTS[test][1]))
            add("")
            add("```json")
            add(json.dumps(cur, sort_keys=True))
            add("```")
            add("")

    start = meta.get("start") or {}
    add("## How it was found, and put back")
    add("")
    add("- Found: %s%s." % (SWITCH_NAMES.get(start.get("switch"), "unknown"),
                            ", showing '%s'" % _md(start["effect_name"])
                            if start.get("effect_name") else
                            " (effect id %s, not one of the saved effects)" % (
                                (start.get("current") or {}).get("id"))))
    restore = meta.get("restore")
    if restore:
        add("- Put back: %s, %s%s." % (
            "done" if restore.get("ok") else "NOT CONFIRMED",
            SWITCH_NAMES.get(restore.get("switch_now"), "unknown"),
            ", showing '%s'" % _md(restore["effect"]) if restore.get("effect") else ""))
    else:
        add("- Put back: nothing was changed, or the run ended before it could be.")
    add("")

    odd = list(meta.get("anomalies") or [])
    odd += [{"kind": "disagreement", "test": r["test"], "n": r["n"], "seen": r.get("seen"),
             "reported": r.get("reported")} for r in records if r.get("disagree")]
    notes = meta.get("notes") or []
    api = meta.get("api") or {}
    add("## Notes and oddities")
    add("")
    add("- API calls: %s; failed: %s; retried: %s; answered 'too soon' (20000): %s." % (
        api.get("calls"), api.get("failed"), api.get("retried"), api.get("rate_limited")))
    for text in notes:
        add("- " + _md(text))
    for item in odd:
        add("- %s" % _md(", ".join("%s=%s" % (k, v) for k, v in sorted(item.items()))))
    add("")
    add("## Files")
    add("")
    add("- `report.md`: this report")
    add("- `steps.jsonl`: one record per test, with every reading")
    add("- `events.jsonl`: every request and the cloud's answer (no credentials, no device id)")
    add("- `meta.json`, `start_detail.json`: the run, and the device detail as found")
    add("- `console.log`: what the terminal showed")
    add("")
    path = os.path.join(run_dir, "report.md")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines))
    return path


def _cloud_text(rec):
    if rec.get("rejected"):
        return rec.get("err") or "error %s (%s)" % (rec.get("code"), rec.get("desc"))
    codes = rec.get("codes") or [rec.get("code")]
    return "success" if all(c == 0 for c in codes) else ", ".join(
        "%s" % ("no answer" if c is None else c) for c in codes)


# --------------------------------------------------------------------------- #
# Running it                                                                   #
# --------------------------------------------------------------------------- #


def resolve_tz(name):
    """The home's time zone: --tz, else this computer's."""
    if name:
        try:
            from zoneinfo import ZoneInfo

            return ZoneInfo(name), name
        except Exception:  # no zoneinfo module, or no zone data installed
            say("! This Python cannot load the time zone '%s'; using this computer's clock"
                " instead." % name)
    local = datetime.now(timezone.utc).astimezone()
    return local.tzinfo, "this computer's local time (%s)" % local.strftime("%Z, UTC%z")


def resolve_credentials(interactive):
    client_id = os.environ.get("TRIMLIGHT_CLIENT_ID")
    secret = os.environ.get("TRIMLIGHT_CLIENT_SECRET")
    if client_id and secret:
        return client_id.strip(), secret.strip()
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


def make_run_dir(explicit):
    name = "trimlight-preview-probe-" + datetime.now(timezone.utc).astimezone().strftime(
        "%Y%m%d-%H%M%S")
    import tempfile

    for base in (explicit, os.getcwd(), os.path.expanduser("~"), tempfile.gettempdir()):
        if not base:
            continue
        path = base if base == explicit else os.path.join(base, name)
        try:
            os.makedirs(path, exist_ok=True)
            probe = os.path.join(path, ".write-test")
            with open(probe, "w") as handle:
                handle.write("")
            os.remove(probe)
            return os.path.abspath(path)
        except OSError:
            continue
    raise Abort("Could not create a folder for the results.")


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


def load_records(run_dir):
    records = []
    try:
        with open(os.path.join(run_dir, "steps.jsonl"), encoding="utf-8") as handle:
            for line in handle:
                try:
                    records.append(json.loads(line))
                except ValueError:
                    continue  # a half-written last line from a crash
    except OSError:
        pass
    return records


def report_only(run_dir):
    try:
        with open(os.path.join(run_dir, "meta.json"), encoding="utf-8") as handle:
            meta = json.load(handle)
    except (OSError, ValueError):
        raise Abort("%s has no meta.json: it is not a run folder of this script."
                    % run_dir) from None
    result = analyze(meta, load_records(run_dir))
    path = write_report(run_dir, meta, result)
    for item in result["bottom"]:
        say("* " + item)
    say("Report: %s" % path)
    return 0


def estimate(opts, has_saved):
    """How long the run takes, in seconds, and about how many questions it asks."""
    quick = opts["depth"] == "quick"
    lit_tests = 10 if quick else 12
    seconds = 40 + lit_tests * 16 + opts["soak"] * 60 + 35
    questions = lit_tests + 1 + (1 if opts["soak"] > 0 else 0)
    if not opts["lit_only"]:
        plan = [s for s in PLAN_OFF[opts["depth"]] if has_saved or s not in NEEDS_SAVED]
        seconds += len(plan) * 68
        questions += len(plan)
    if opts["timer"]:
        seconds += 60
        questions += 2
    return seconds + 45, questions


def _interrupt(signum, frame):
    raise KeyboardInterrupt


def finish(probe, run_dir, code):
    """Put the controller back, then write the report, whatever happened before."""
    try:
        probe.restore()
    except KeyboardInterrupt:
        probe.meta.setdefault("notes", []).append("The restore was stopped by hand.")
        say("  Restore skipped. Set the controller back in the Trimlight app.")
    except Exception as err:  # the restore is best-effort; say what to do instead
        probe.meta.setdefault("notes", []).append("The restore failed: %s" % err)
        say("  ! Could not put everything back (%s). Set it back in the Trimlight app." % err)
    probe.meta["duration"] = probe.clock.now() - probe.started
    probe.meta["watching"] = probe.watching
    if probe.start is not None and probe.cloud.changed:
        probe.meta["effects_after"] = [e.get("id") for e in probe.effects]
    probe.save_meta()
    result = analyze(probe.meta, probe.records)
    path = write_report(run_dir, probe.meta, result)
    probe.journal.close()
    archive = make_zip(run_dir)
    say("")
    say("=" * 72)
    for item in result["bottom"]:
        say("* " + item)
    say("=" * 72)
    say("Report:     %s" % path)
    if archive:
        say("Send this:  %s" % archive)
    say("Now re-enable the Trimlight integration in Home Assistant.")
    return code


def real_run(args):
    interactive = sys.stdin.isatty() and not args.yes
    tz, tz_text = resolve_tz(args.tz)
    clock = RealClock(float(os.environ.get("TRIMLIGHT_PROBE_SPEED") or 1))
    say("Trimlight preview probe %s" % VERSION)
    say("")
    client_id, secret = resolve_credentials(interactive)
    run_dir = make_run_dir(args.out)
    human = TerminalHuman() if interactive else NoHuman()
    return conduct(HttpTransport(client_id, secret, clock), clock, tz, tz_text, human,
                   run_dir, args)


def conduct(transport, clock, tz, tz_text, human, run_dir, args):
    """Everything from choosing the controller to the report."""
    interactive = human.interactive
    OUT.attach(os.path.join(run_dir, "console.log"))
    journal = Journal(run_dir, clock, tz)
    journal.event("start", version=VERSION, python=sys.version.split()[0],
                  platform=sys.platform, tz=tz_text,
                  argv=[a for a in sys.argv[1:] if "secret" not in a.lower()])
    depth = "quick" if args.quick else "standard"
    soak = args.soak if args.soak is not None else (2.0 if args.quick else 5.0)
    opts = {"depth": depth, "soak": max(0.0, soak), "lit_only": bool(args.lit_only),
            "timer": not args.no_timer, "device": args.device}
    cloud = Cloud(transport, clock, journal, tz)
    probe = Probe(cloud, clock, journal, human, opts)
    probe.meta.update(started_at=journal.stamp(), tz=tz_text, python=sys.version.split()[0],
                      platform=sys.platform)

    say("Results folder: %s" % run_dir)
    say("Clock sent to the controller: %s, now %s. If that is not the time at home, stop"
        " (Ctrl-C) and pass --tz, e.g. --tz America/New_York." % (
            tz_text, probe.local_now().strftime("%a %d %b %H:%M")))
    probe.pick_device()
    if interactive:
        say("")
        say("Before it starts:")
        say("  1. In Home Assistant, disable the Trimlight integration for the duration:")
        say("     Settings > Devices & services > Trimlight > three-dot menu > Disable.")
        say("     Its polling every 30 s changes what the controller does with commands")
        say("     while it is off, which is part of what this measures.")
        say("  2. Close the Trimlight app on your phone.")
        say("  3. The lights will switch on and off, and show test patterns, for the whole run.")
        say("  4. Keep this Mac's lid open until the run ends. It is kept from sleeping, but")
        say("     closing the lid can still put it to sleep.")
        human.pause("Press Enter when that is done.")
    probe.preflight()
    start = probe.start
    say("")
    say("Controller: %s (%s), firmware %s, %d saved effects." % (
        probe.meta["device"].get("name"), probe.meta["device"].get("id"),
        probe.meta["device"].get("fw") or "unknown", len(probe.effects)))
    say("  Right now it is %s%s." % (
        SWITCH_NAMES.get(start["switch"], "in switch state %s" % start["switch"]),
        ", showing '%s'" % start["effect_name"] if start["effect_name"] else
        " (showing a pattern that is not one of its saved effects)"
        if start["current"] else ""))
    if probe.S:
        say("  Between tests the strip is brought on with '%s'." % probe.S["name"])
    else:
        say("  It has no saved effects, so the tests that show one are left out.")
    say("  It is put back as it is now at the end, also if you stop it with Ctrl-C.")
    total, questions = estimate(opts, probe.S is not None)
    say("")
    say("The run takes about %s:" % fmt_dur(total))
    say("  Part 1, lights on: test patterns shown with preview, one left up for %s while"
        " polled, then off and on again." % fmt_dur(opts["soak"] * 60))
    if not opts["lit_only"]:
        say("  Part 2, from off: short trials, each switching the lights off for half a"
            " minute and then sending one command sequence.")
    if opts["timer"]:
        say("  Part 3: the controller on its own timer, then a preview.")
    if interactive:
        probe.watching = not args.no_watch and human.confirm(
            "Can you see the lights for the whole run? I'll ask about %d short questions"
            " ('do you see red and white blocks?'), each answered with one key. Your eyes"
            " are the check that what the controller reports is what it shows." % questions,
            default=True)
        human.pause("Press Enter to start. Ctrl-C at any point stops cleanly.")
    probe.meta["watching"] = probe.watching
    journal.event("plan", opts=opts, watching=probe.watching, estimate=total)
    probe.save_meta()

    keep_awake()
    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _interrupt)
    code = 0
    try:
        probe.run()
    except KeyboardInterrupt:
        probe.meta["stopped"] = "it was stopped by hand after %s." % fmt_dur(
            clock.now() - probe.started)
        say("\nStopping. Give it a minute to put the controller back...")
    except Abort as err:
        probe.meta["stopped"] = str(err)
        say("\n! " + str(err))
        code = 1
    except Exception as err:  # whatever happens, put things back and report
        import traceback

        probe.meta["stopped"] = "the script hit an error (%s: %s)." % (type(err).__name__, err)
        journal.event("crash", trace=traceback.format_exc())
        say("\n! The script hit an error: %s: %s" % (type(err).__name__, err))
        code = 1
    return finish(probe, run_dir, code)


def build_parser():
    parser = argparse.ArgumentParser(
        description="Find out what a Trimlight Edge controller does with previews"
                    " (effect/preview), for a show_pattern action.")
    depth = parser.add_mutually_exclusive_group()
    depth.add_argument("--quick", action="store_true",
                       help="fewer repeats and a 2-minute soak: about 15 minutes")
    depth.add_argument("--report", metavar="DIR",
                       help="write a run's report again from its records; sends nothing")
    parser.add_argument("--lit-only", action="store_true",
                        help="skip the tests from off (part 2)")
    parser.add_argument("--soak", type=float, metavar="MINUTES",
                        help="how long one preview is watched under polling (default 5,"
                             " --quick 2, 0 skips it)")
    parser.add_argument("--no-timer", action="store_true", help="skip the timer test (part 3)")
    parser.add_argument("--no-watch", action="store_true",
                        help="ask nothing about the lights; go by the controller's reports")
    parser.add_argument("--yes", action="store_true",
                        help="ask nothing at all (implies --no-watch)")
    parser.add_argument("--device", help="controller name, when the account has several")
    parser.add_argument("--tz", help="the home's time zone, e.g. America/New_York (default:"
                                     " this computer's)")
    parser.add_argument("--out", help="folder to write the results into")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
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
