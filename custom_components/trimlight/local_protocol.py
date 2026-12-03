"""Wire format of the Trimlight Edge's local (LAN) protocol.

Encoding and decoding only: no I/O and no Home Assistant imports, so every
byte layout here can be tested on its own.

Trimlight does not document this protocol. What is here follows the
description published by the ha-trimlight-local project
(https://github.com/ayomomor/ha-trimlight-local, PROTOCOL.md, MIT licence),
which was worked out from the Trimlight app and checked by its author against
one real controller. Where that description marks something as a guess, the
code here avoids depending on it.

A controller speaks two framings on TCP port 8586:

* the "S-frame", used only for the verify handshake straight after connecting;
* the "SPTECH" frame, used for everything else. All light control goes
  through its pass-through command, whose body is a sub-command, a length and
  the sub-command's data.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime

TCP_PORT = 8586
DISCOVERY_PORT = 8589  # controllers listen here for discovery requests
DISCOVERY_REPLY_PORT = 8588  # and send their replies to this port

MAGIC = b"SPTECH"
# "SPTECH", the command and a 24-bit big-endian length.
HEADER_LEN = 10
# An MD5 of the plaintext body and the one-byte XOR key, which follow the
# header of every frame except the short-form ones below.
DIGEST_AND_KEY_LEN = 17
# Larger than anything a controller sends (a full sync is about 3.4 KB), small
# enough that a garbage length cannot make the reader wait for megabytes.
MAX_FRAME_PAYLOAD = 65_536

CMD_VERIFY = 0x01
CMD_PASSTHROUGH = 0x04
CMD_DISCOVERY = 0x06
CMD_HEARTBEAT = 0x0B
# Replies to these carry no MD5 and no key: the body follows the header.
SHORT_FORM_COMMANDS = frozenset({CMD_DISCOVERY, CMD_HEARTBEAT})

SUB_SET_SWITCH_STATE = 0x02
SUB_SHOW_EFFECT = 0x04
SUB_MODIFY_EFFECT = 0x0E
SUB_ADD_EFFECT = 0x0F
SUB_SYNC = 0x15

# Effect categories as the controller numbers them. The cloud API's field
# tables number the same things one lower (0 built-in, 1 custom).
CATEGORY_BUILTIN = 1
CATEGORY_CUSTOM = 2
CATEGORY_MUSIC = 3
_CATEGORIES = frozenset({CATEGORY_BUILTIN, CATEGORY_CUSTOM, CATEGORY_MUSIC})

SEGMENT_COUNT = 30
# A custom pattern's segments are [count, R, G, B] on older MCU firmware and
# [count, R, G, B, flag] on newer.
SEGMENT_SIZE_V1 = 4
SEGMENT_SIZE_V2 = 5
_SEGMENT_SIZES = (SEGMENT_SIZE_V2, SEGMENT_SIZE_V1)
# MCU firmware version from which the five-byte segment is used.
_V2_FROM_MCU_VERSION = 19

NAME_LEN = 25
# id, name, category, mode, speed, brightness, pixelLen, reverse.
LIBRARY_BASE_LEN = 1 + NAME_LEN + 6
_MUSIC_ENTRY_LEN = LIBRARY_BASE_LEN + 1
_OFFSET_CATEGORY = 1 + NAME_LEN
_OFFSET_MODE = _OFFSET_CATEGORY + 1
_OFFSET_SPEED = _OFFSET_CATEGORY + 2
_OFFSET_BRIGHTNESS = _OFFSET_CATEGORY + 3
_OFFSET_PIXEL_LEN = _OFFSET_CATEGORY + 4
_OFFSET_REVERSE = _OFFSET_CATEGORY + 5

# The Trimlight app's own limit on saved effects.
MAX_LIBRARY_ENTRIES = 60

DISCOVERY_REQUEST = MAGIC + bytes((CMD_DISCOVERY, 0, 0, 0))

_STANDARD_B64 = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
# The verify handshake uses Base64 with its alphabet shuffled.
_VERIFY_B64 = b"0dY8ubicPgrReph1ENo9jvCn67y2tFQ5HWJIwOVZzDfkT3K4GSsABlqUXaMLxm+/"
_TO_STANDARD_B64 = bytes.maketrans(_VERIFY_B64, _STANDARD_B64)
_FROM_STANDARD_B64 = bytes.maketrans(_STANDARD_B64, _VERIFY_B64)

_S_FRAME_MARKER = 0x53
S_FRAME_HEADER_LEN = 6


class ProtocolError(Exception):
    """Raised when bytes from a controller do not fit the protocol."""


# ---------------------------------------------------------------------- #
# Verify handshake                                                         #
# ---------------------------------------------------------------------- #


def verify_b64_encode(data: bytes) -> bytes:
    """Encode ``data`` in the handshake's Base64, without padding."""
    return base64.b64encode(data).rstrip(b"=").translate(_FROM_STANDARD_B64)


def verify_b64_decode(text: bytes) -> bytes:
    """Decode the handshake's Base64, with or without padding."""
    text = text.strip(b"\x00\r\n \t").rstrip(b"=")
    if any(char not in _VERIFY_B64 for char in text):
        raise ProtocolError("verify reply is not in the handshake's Base64")
    standard = text.translate(_TO_STANDARD_B64)
    standard += b"=" * (-len(standard) % 4)
    try:
        return base64.b64decode(standard, validate=True)
    except (binascii.Error, ValueError) as err:
        raise ProtocolError(f"verify reply does not decode: {err}") from err


def build_verify_request(challenge: bytes) -> bytes:
    """Wrap a three-byte challenge in the S-frame the controller expects."""
    text = verify_b64_encode(challenge)
    return (
        bytes((_S_FRAME_MARKER, 1, 0))
        + len(text).to_bytes(2, "big")
        + bytes((len(text),))
        + text
    )


def parse_s_frame_header(header: bytes) -> tuple[int, int, int, int]:
    """Return an S-frame header's (frame count, index, total length, length)."""
    if len(header) != S_FRAME_HEADER_LEN or header[0] != _S_FRAME_MARKER:
        raise ProtocolError(f"not a verify reply: {header.hex()}")
    return header[1], header[2], int.from_bytes(header[3:5], "big"), header[5]


def expected_verify_check(challenge: bytes) -> int:
    """Return the check byte a controller answers a challenge with."""
    first, second, third = challenge
    return (((first ^ third) << 2) ^ second) & 0xFF


@dataclass(frozen=True)
class VerifyInfo:
    """What a controller says about itself in its verify reply."""

    check: int
    module_version: int | None = None
    version_text: str | None = None
    mcu_version: int | None = None

    @property
    def firmware_name(self) -> str | None:
        """Return the firmware version in the form the cloud API reports it.

        The cloud's ``fwVersionName`` looks like ``1.17.4171``: the Wi-Fi
        module's version text followed by the MCU version in decimal.
        """
        if self.version_text is None:
            return None
        if self.mcu_version is None:
            return self.version_text
        return f"{self.version_text}.{self.mcu_version}"


def parse_verify_reply(text: bytes) -> VerifyInfo:
    """Decode a verify reply's payload.

    Decoded, it is ``check, module version (2), n, version text (n), MCU
    version (2)``. Only the check byte is required; a shorter reply simply
    leaves the versions unknown.
    """
    data = verify_b64_decode(text)
    if not data:
        raise ProtocolError("verify reply is empty")
    check = data[0]
    module_version = int.from_bytes(data[1:3], "big") if len(data) >= 3 else None
    version_text: str | None = None
    mcu_version: int | None = None
    if len(data) >= 4:
        text_len = data[3]
        if len(data) >= 4 + text_len:
            version_text = data[4 : 4 + text_len].decode("ascii", errors="replace")
            if len(data) >= 6 + text_len:
                mcu_version = int.from_bytes(data[4 + text_len : 6 + text_len], "big")
    return VerifyInfo(check, module_version, version_text, mcu_version)


# ---------------------------------------------------------------------- #
# SPTECH frames                                                            #
# ---------------------------------------------------------------------- #


def build_frame(command: int, body: bytes, *, key: int | None = None) -> bytes:
    """Build a full SPTECH frame.

    The body travels XORed with a random one-byte key, and the frame carries
    the MD5 of the plaintext so the receiver can check it.
    """
    if key is None:
        key = secrets.randbelow(255)
    digest = hashlib.md5(body, usedforsecurity=False).digest()
    return (
        MAGIC
        + bytes((command,))
        + len(body).to_bytes(3, "big")
        + digest
        + bytes((key,))
        + bytes(byte ^ key for byte in body)
    )


def parse_frame_header(header: bytes) -> tuple[int, int]:
    """Return a frame header's (command, payload length)."""
    if len(header) != HEADER_LEN or header[:6] != MAGIC:
        raise ProtocolError(f"not a controller frame: {header.hex()}")
    length = int.from_bytes(header[7:10], "big")
    if length > MAX_FRAME_PAYLOAD:
        raise ProtocolError(f"frame claims an implausible {length} bytes")
    return header[6], length


def decode_frame_payload(digest_and_key: bytes, payload: bytes) -> bytes:
    """Return a full frame's plaintext body, checked against its MD5."""
    digest, key = digest_and_key[:16], digest_and_key[16]
    body = bytes(byte ^ key for byte in payload)
    if hashlib.md5(body, usedforsecurity=False).digest() != digest:
        raise ProtocolError("frame failed its checksum")
    return body


def passthrough(sub: int, data: bytes = b"") -> bytes:
    """Build a pass-through body: sub-command, 16-bit length, data."""
    return bytes((sub,)) + len(data).to_bytes(2, "big") + data


def passthrough_frame(sub: int, data: bytes = b"") -> bytes:
    """Build the whole frame for a pass-through sub-command."""
    return build_frame(CMD_PASSTHROUGH, passthrough(sub, data))


def parse_passthrough(body: bytes) -> tuple[int, bytes]:
    """Split a pass-through body into its sub-command and data."""
    if len(body) < 3:
        raise ProtocolError(f"pass-through reply too short: {body.hex()}")
    length = int.from_bytes(body[1:3], "big")
    if len(body) - 3 < length:
        raise ProtocolError(
            f"pass-through reply declares {length} bytes, carries {len(body) - 3}"
        )
    return body[0], body[3 : 3 + length]


def sync_request_data(now: datetime) -> bytes:
    """Build the data of a sync request, which also carries the time.

    A controller in automatic time mode sets its clock from this, as it does
    whenever the Trimlight app connects.
    """
    return bytes(
        (
            now.year % 100,
            now.month,
            now.day,
            now.isoweekday(),  # Monday = 1 … Sunday = 7
            now.hour,
            now.minute,
            now.second,
        )
    )


# ---------------------------------------------------------------------- #
# Sync reply                                                               #
# ---------------------------------------------------------------------- #


@dataclass(frozen=True)
class Segment:
    """One of a custom pattern's 30 colour runs."""

    count: int
    red: int = 0
    green: int = 0
    blue: int = 0
    # 0 only for the app's "no colour" swatch; 1 everywhere else, unused
    # segments included. Controllers with four-byte segments have no flag.
    flag: int = 1

    @property
    def lit(self) -> tuple[int, int, int, int] | None:
        """Return what this segment shows, or None if it is unused."""
        if self.count == 0:
            return None
        return (self.count, self.red, self.green, self.blue)


@dataclass(frozen=True)
class LibraryEntry:
    """A saved effect, as the controller stores it."""

    raw: bytes
    effect_id: int
    name: str
    category: int
    mode: int
    speed: int
    brightness: int
    pixel_len: int
    reverse: int
    segments: tuple[Segment, ...] = ()


@dataclass(frozen=True)
class CurrentEffect:
    """What the controller shows in manual mode.

    While a music effect runs the controller reports only its category and
    number, so the remaining fields are None.
    """

    category: int
    mode: int
    speed: int | None = None
    brightness: int | None = None
    pixel_len: int | None = None
    reverse: int | None = None
    segments: tuple[Segment, ...] = ()


@dataclass(frozen=True)
class DailySchedule:
    """One of the controller's two daily timers."""

    enabled: bool
    effect_id: int
    repeat: int
    on_hour: int
    on_minute: int
    off_hour: int
    off_minute: int


@dataclass(frozen=True)
class CalendarEntry:
    """A date-range timer."""

    entry_id: int
    effect_id: int
    start_month: int
    start_day: int
    end_month: int
    end_day: int
    on_hour: int
    on_minute: int
    off_hour: int
    off_minute: int


@dataclass(frozen=True)
class SyncState:
    """A controller's state, decoded from a sync reply.

    The blocks after the library are None when the reply ends before them,
    which older firmware is said to do.
    """

    switch_state: int
    ic_type: int
    channel_order: int
    ports: tuple[tuple[int, int], ...]
    mcu_version: int
    segment_size: int
    library: tuple[LibraryEntry, ...]
    combined_effect_ids: tuple[int, ...] | None = None
    combined_interval: int | None = None
    calendar: tuple[CalendarEntry, ...] | None = None
    daily: tuple[DailySchedule, ...] | None = None
    current: CurrentEffect | None = None

    def entry(self, effect_id: int) -> LibraryEntry | None:
        """Return the saved effect with this id, if there is one."""
        return next((e for e in self.library if e.effect_id == effect_id), None)


class _Cursor:
    """Reads a byte string front to back, refusing to run off its end."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._pos = 0

    @property
    def remaining(self) -> int:
        return len(self._data) - self._pos

    def take(self, size: int) -> bytes:
        if size > self.remaining:
            raise ProtocolError(
                f"sync reply ends {size - self.remaining} bytes early"
                f" at offset {self._pos}"
            )
        chunk = self._data[self._pos : self._pos + size]
        self._pos += size
        return chunk

    def byte(self) -> int:
        return self.take(1)[0]

    def word(self) -> int:
        return int.from_bytes(self.take(2), "big")


def decode_name(raw: bytes) -> str:
    """Decode an effect name: one byte per character, ended by 00 or ff."""
    end = len(raw)
    for stop in (0x00, 0xFF):
        found = raw.find(stop)
        if found != -1:
            end = min(end, found)
    return raw[:end].decode("latin-1")


def encode_name(name: str) -> bytes:
    """Encode an effect name into its fixed 25-byte field."""
    encoded = name.encode("latin-1", errors="replace")[:NAME_LEN]
    return encoded.ljust(NAME_LEN, b"\x00")


def _parse_segments(raw: bytes, segment_size: int) -> tuple[Segment, ...]:
    segments = []
    for start in range(0, len(raw), segment_size):
        count, red, green, blue = raw[start : start + 4]
        flag = raw[start + 4] if segment_size == SEGMENT_SIZE_V2 else 1
        segments.append(Segment(count, red, green, blue, flag))
    return tuple(segments)


def encode_segments(segments: tuple[Segment, ...], segment_size: int) -> bytes:
    """Encode a pattern's segments, padding with unused ones to all 30."""
    padded = list(segments[:SEGMENT_COUNT])
    padded += [Segment(0)] * (SEGMENT_COUNT - len(padded))
    out = bytearray()
    for segment in padded:
        out += bytes((segment.count, segment.red, segment.green, segment.blue))
        if segment_size == SEGMENT_SIZE_V2:
            out.append(segment.flag)
    return bytes(out)


def library_entry_len(category: int, segment_size: int) -> int:
    """Return how many bytes a saved effect of this category takes."""
    if category == CATEGORY_CUSTOM:
        return LIBRARY_BASE_LEN + SEGMENT_COUNT * segment_size
    if category == CATEGORY_MUSIC:
        return _MUSIC_ENTRY_LEN
    return LIBRARY_BASE_LEN


def parse_library_entry(raw: bytes, segment_size: int) -> LibraryEntry:
    """Decode one saved effect from exactly its own bytes."""
    category = raw[_OFFSET_CATEGORY]
    segments: tuple[Segment, ...] = ()
    if category == CATEGORY_CUSTOM:
        segments = _parse_segments(raw[LIBRARY_BASE_LEN:], segment_size)
    return LibraryEntry(
        raw=bytes(raw),
        effect_id=raw[0],
        name=decode_name(raw[1 : 1 + NAME_LEN]),
        category=category,
        mode=raw[_OFFSET_MODE],
        speed=raw[_OFFSET_SPEED],
        brightness=raw[_OFFSET_BRIGHTNESS],
        pixel_len=raw[_OFFSET_PIXEL_LEN],
        reverse=raw[_OFFSET_REVERSE],
        segments=segments,
    )


def build_library_entry(
    *,
    effect_id: int,
    name: str,
    category: int,
    mode: int,
    speed: int,
    brightness: int,
    pixel_len: int = 0,
    reverse: int = 0,
    segments: tuple[Segment, ...] = (),
    segment_size: int,
) -> bytes:
    """Encode a new saved effect."""
    raw = bytes((effect_id,)) + encode_name(name)
    raw += bytes((category, mode, speed, brightness, pixel_len, reverse))
    if category == CATEGORY_CUSTOM:
        raw += encode_segments(segments, segment_size)
    return raw


def patch_library_entry(
    entry: LibraryEntry,
    segment_size: int,
    *,
    name: str | None = None,
    mode: int | None = None,
    speed: int | None = None,
    brightness: int | None = None,
    pixel_len: int | None = None,
    reverse: int | None = None,
    segments: tuple[Segment, ...] | None = None,
) -> bytes:
    """Return a saved effect's bytes with only the given fields changed.

    Starting from the controller's own bytes keeps everything this code has
    no opinion on exactly as it was: padding after the name, the extra byte
    of a music entry, and whatever sits in a pattern's unused segments. A
    field is rewritten only when its meaning changes, so re-saving an effect
    as it already is produces identical bytes.
    """
    raw = bytearray(entry.raw)
    if name is not None and name != entry.name:
        raw[1 : 1 + NAME_LEN] = encode_name(name)
    for offset, value in (
        (_OFFSET_MODE, mode),
        (_OFFSET_SPEED, speed),
        (_OFFSET_BRIGHTNESS, brightness),
        (_OFFSET_PIXEL_LEN, pixel_len),
        (_OFFSET_REVERSE, reverse),
    ):
        if value is not None:
            raw[offset] = value
    if (
        segments is not None
        and entry.category == CATEGORY_CUSTOM
        and not same_pattern(segments, entry.segments, flags=True)
    ):
        raw[LIBRARY_BASE_LEN:] = encode_segments(segments, segment_size)
    return bytes(raw)


def same_pattern(
    first: tuple[Segment, ...], second: tuple[Segment, ...], *, flags: bool = False
) -> bool:
    """Return True if two segment lists show the same pattern.

    An unused segment's colour bytes mean nothing, so they are not compared,
    and neither is how many unused segments trail the pattern. ``flags`` also
    compares the "no colour" flag of the segments that are in use.
    """

    def normalise(segments: tuple[Segment, ...]) -> list[tuple[int, ...] | None]:
        shown: list[tuple[int, ...] | None] = []
        for segment in segments:
            lit = segment.lit
            if lit is not None and flags:
                lit = (*lit, segment.flag)
            shown.append(lit)
        while shown and shown[-1] is None:
            shown.pop()
        return shown

    return normalise(first) == normalise(second)


def shows_entry(current: CurrentEffect | None, entry: LibraryEntry) -> bool:
    """Return True if the controller reports it is showing a saved effect.

    The controller does not say which saved effect is running, only what the
    running pattern is, so this compares content. Brightness is part of it:
    showing an effect applies the brightness it is saved with, which is how a
    brightness change is told from the same effect at its old brightness.
    """
    if current is None or current.category != entry.category:
        return False
    if entry.category == CATEGORY_MUSIC:
        return current.mode == entry.mode
    if (current.mode, current.speed, current.brightness) != (
        entry.mode,
        entry.speed,
        entry.brightness,
    ):
        return False
    if entry.category == CATEGORY_CUSTOM:
        return same_pattern(current.segments, entry.segments)
    return (current.pixel_len, current.reverse) == (entry.pixel_len, entry.reverse)


def _parse_current(cursor: _Cursor, segment_size: int) -> CurrentEffect:
    category = cursor.byte()
    if category == CATEGORY_MUSIC:
        return CurrentEffect(category, cursor.byte())
    mode, speed, brightness, pixel_len, reverse = cursor.take(5)
    segments: tuple[Segment, ...] = ()
    if category == CATEGORY_CUSTOM:
        segments = _parse_segments(
            cursor.take(SEGMENT_COUNT * segment_size), segment_size
        )
    return CurrentEffect(category, mode, speed, brightness, pixel_len, reverse, segments)


def _tail_is_exact(cursor: _Cursor) -> bool:
    """Return True if what follows the current effect has the expected shape.

    The reply ends with music settings (5 bytes), a port mask, two
    count-prefixed lists, the time mode, the clock (6) and one more byte.
    Reading the wrong segment size shifts everything after the first custom
    pattern, so the reply ending exactly where this layout says it should is
    strong evidence the right size was used.
    """
    try:
        cursor.take(6)  # music settings and the port mask
        cursor.take(cursor.byte())  # older lightning list
        cursor.take(2 * cursor.byte())  # overlay list
        cursor.take(8)  # time mode, clock, weekday
    except ProtocolError:
        return False
    return cursor.remaining == 0


def _parse_sync(data: bytes, segment_size: int) -> tuple[SyncState, bool]:
    """Decode a sync reply for one segment size; also say if it fit exactly."""
    cursor = _Cursor(data)
    switch_state = cursor.byte()
    ic_type = cursor.byte()
    channel_order = cursor.byte()
    ports = tuple((cursor.word(), cursor.word()) for _ in range(4))
    mcu_version = cursor.word()
    cursor.byte()  # music sensitivity
    if switch_state not in (0, 1, 2):
        raise ProtocolError(f"unknown switch state {switch_state}")

    library = []
    for _ in range(cursor.byte()):
        base = cursor.take(LIBRARY_BASE_LEN)
        category = base[_OFFSET_CATEGORY]
        if category not in _CATEGORIES:
            raise ProtocolError(f"saved effect {base[0]} has category {category}")
        rest = cursor.take(library_entry_len(category, segment_size) - len(base))
        library.append(parse_library_entry(base + rest, segment_size))
    if len({entry.effect_id for entry in library}) != len(library):
        raise ProtocolError("two saved effects share an id")

    state: dict = {}
    exact = False
    if cursor.remaining:
        count = cursor.byte()
        state["combined_effect_ids"] = tuple(cursor.take(count))
        state["combined_interval"] = cursor.byte()
    if cursor.remaining:
        entries = []
        for _ in range(cursor.byte()):
            entry = CalendarEntry(*cursor.take(10))
            if not (
                1 <= entry.start_month <= 12
                and 1 <= entry.end_month <= 12
                and entry.on_hour <= 24
                and entry.off_hour <= 24
            ):
                raise ProtocolError(f"implausible calendar entry {entry}")
            entries.append(entry)
        state["calendar"] = tuple(entries)
    if cursor.remaining:
        schedules = []
        for _ in range(2):
            enabled, effect_id, repeat, on_h, on_m, off_h, off_m = cursor.take(7)
            if enabled > 1 or on_h > 24 or off_h > 24 or on_m > 60 or off_m > 60:
                raise ProtocolError("implausible daily schedule")
            schedules.append(
                DailySchedule(bool(enabled), effect_id, repeat, on_h, on_m, off_h, off_m)
            )
        state["daily"] = tuple(schedules)
    if cursor.remaining:
        current = _parse_current(cursor, segment_size)
        if current.category not in _CATEGORIES:
            raise ProtocolError(f"current effect has category {current.category}")
        state["current"] = current
        exact = _tail_is_exact(cursor)

    return (
        SyncState(
            switch_state=switch_state,
            ic_type=ic_type,
            channel_order=channel_order,
            ports=ports,
            mcu_version=mcu_version,
            segment_size=segment_size,
            library=tuple(library),
            **state,
        ),
        exact,
    )


def parse_sync(data: bytes) -> SyncState:
    """Decode the data of a sync reply.

    The size of a custom pattern's segments depends on the MCU firmware, and
    the published rule for telling which (version 19 and up uses five bytes)
    leaves it open whether the whole version word is meant. So the reply is
    decoded both ways: the size under which it ends exactly where the layout
    says it should wins, and failing that, the first size under which it
    decodes at all, starting with the one the version suggests.
    """
    if len(data) < 21:
        raise ProtocolError(f"sync reply is only {len(data)} bytes")
    mcu_version = int.from_bytes(data[19:21], "big")
    sizes = _SEGMENT_SIZES if mcu_version >= _V2_FROM_MCU_VERSION else _SEGMENT_SIZES[::-1]

    fallback: SyncState | None = None
    first_error: ProtocolError | None = None
    for segment_size in sizes:
        try:
            state, exact = _parse_sync(data, segment_size)
        except ProtocolError as err:
            first_error = first_error or err
            continue
        if exact:
            return state
        fallback = fallback or state
    if fallback is not None:
        return fallback
    raise first_error or ProtocolError("sync reply does not decode")


def unused_effect_id(state: SyncState) -> int | None:
    """Return the id a new saved effect should take, as the app picks it.

    The smallest id from 1 that no saved effect uses; None when the library
    is full. With room for 60 effects that is never above 60, which keeps it
    clear of 200, the id that stands for the combined effect.
    """
    if len(state.library) >= MAX_LIBRARY_ENTRIES:
        return None
    used = {entry.effect_id for entry in state.library}
    return next(
        candidate
        for candidate in range(1, MAX_LIBRARY_ENTRIES + 1)
        if candidate not in used
    )


# ---------------------------------------------------------------------- #
# Discovery                                                                #
# ---------------------------------------------------------------------- #


@dataclass(frozen=True)
class DiscoveryReply:
    """A controller's answer to a discovery request."""

    device_code: str
    name: str


def parse_discovery_reply(datagram: bytes) -> DiscoveryReply | None:
    """Decode a discovery reply; None for anything that is not one.

    The frame is short-form: no MD5 and no XOR. After two bytes come the
    device code and the name, each prefixed with its length.
    """
    if len(datagram) < HEADER_LEN + 3 or datagram[:6] != MAGIC:
        return None
    if datagram[6] != CMD_DISCOVERY:
        return None
    if int.from_bytes(datagram[7:10], "big") != len(datagram) - HEADER_LEN:
        return None
    body = datagram[HEADER_LEN + 2 :]
    fields = []
    for _ in range(2):
        if not body or len(body) - 1 < body[0]:
            return None
        fields.append(body[1 : 1 + body[0]])
        body = body[1 + body[0] :]
    device_code = fields[0].decode("ascii", errors="replace").strip()
    if not device_code:
        return None
    return DiscoveryReply(device_code, fields[1].decode("utf-8", errors="replace").strip())
