"""Local (LAN) client for Trimlight Edge controllers.

Talks to a controller directly on TCP port 8586, with no Trimlight account
and no internet. It offers the calls the cloud client does and reports a
controller's state in the cloud API's shape, so the light entity works the
same over either.

Three things about a controller shape everything here:

* It serves one app at a time. While one is connected, an app on another
  device gets no answer. So a connection is opened for a poll or a command
  and closed again, rather than held: holding it would lock the Trimlight
  phone app out for as long as Home Assistant runs.
* It acknowledges nothing. A command either shows up in the next sync or it
  doesn't, and now and then one is dropped. So every command is followed by
  a sync to read the result back, and is sent again if it did not take.
* It ignores a request that follows the previous one too closely, so
  everything sent is paced.

See ``local_protocol`` for the wire format and where it comes from.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import socket
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.util import dt as dt_util

from .api import TrimlightApiError
from .const import (
    LOCAL_ERROR_LIBRARY_FULL,
    LOCAL_ERROR_NO_SUCH_EFFECT,
)
from .local_protocol import (
    CATEGORY_BUILTIN,
    CATEGORY_CUSTOM,
    CATEGORY_MUSIC,
    CMD_PASSTHROUGH,
    DIGEST_AND_KEY_LEN,
    DISCOVERY_PORT,
    DISCOVERY_REPLY_PORT,
    DISCOVERY_REQUEST,
    HEADER_LEN,
    MAX_LIBRARY_ENTRIES,
    S_FRAME_HEADER_LEN,
    SHORT_FORM_COMMANDS,
    SUB_ADD_EFFECT,
    SUB_MODIFY_EFFECT,
    SUB_SET_SWITCH_STATE,
    SUB_SHOW_EFFECT,
    SUB_SYNC,
    TCP_PORT,
    CurrentEffect,
    LibraryEntry,
    ProtocolError,
    Segment,
    SyncState,
    VerifyInfo,
    build_library_entry,
    build_verify_request,
    decode_frame_payload,
    expected_verify_check,
    parse_discovery_reply,
    parse_frame_header,
    parse_passthrough,
    parse_s_frame_header,
    parse_sync,
    parse_verify_reply,
    passthrough_frame,
    patch_library_entry,
    shows_entry,
    sync_request_data,
    unused_effect_id,
)

_LOGGER = logging.getLogger(__name__)


class TrimlightLocalConnectError(TrimlightApiError):
    """Raised when no connection to the controller can be made."""


class TrimlightLocalNoAnswerError(TrimlightApiError):
    """Raised when the controller accepts a connection but stays silent.

    That is how a controller treats a second app while it is serving another,
    so this usually means the Trimlight app is open on a phone nearby.
    """


@dataclass(frozen=True)
class LocalTiming:
    """Timeouts and pauses for talking to a controller, in seconds.

    The pauses come from what the published protocol notes measured on a real
    controller; tests shrink them.
    """

    connect_timeout: float = 5.0
    verify_timeout: float = 4.0
    # The Trimlight app waits this long between the handshake and its first
    # request.
    settle_after_verify: float = 0.4
    # A request sent within a few milliseconds of the previous exchange is
    # sometimes ignored.
    request_gap: float = 0.3
    # A sync reply takes up to a second to arrive.
    sync_timeout: float = 3.0
    sync_attempts: int = 3
    # How long after a command before its effect is read back.
    command_settle: float = 0.4
    # A write to the saved effects takes about a second to become readable.
    library_settle: float = 1.0
    command_attempts: int = 3
    # How long a connection is kept after a command, so the commands of one
    # service call (power on, save, show) share it instead of each paying for
    # a connect and a handshake.
    linger: float = 2.0


class _ConnectionLost(Exception):
    """The TCP connection failed in the middle of an exchange."""


class _NoAnswer(Exception):
    """The controller did not reply in time."""


def _describe(err: BaseException) -> str:
    return str(err) or type(err).__name__


class _Connection:
    """An open, verified connection to a controller."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        timing: LocalTiming,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._timing = timing
        self._last_io = 0.0
        self.verify = VerifyInfo(check=0)
        # The state last read over this connection. Nothing else can have
        # changed the controller's saved effects since: it serves no other
        # app while this connection is open.
        self.state: SyncState | None = None

    async def _read(self, size: int) -> bytes:
        try:
            data = await self._reader.readexactly(size)
        except (asyncio.IncompleteReadError, OSError) as err:
            raise _ConnectionLost(_describe(err)) from err
        self._last_io = time.monotonic()
        return data

    async def _write(self, data: bytes) -> None:
        try:
            self._writer.write(data)
            await self._writer.drain()
        except OSError as err:
            raise _ConnectionLost(_describe(err)) from err
        self._last_io = time.monotonic()

    async def send(self, frame: bytes) -> None:
        """Send a frame, keeping the pause the controller needs before it."""
        pause = self._timing.request_gap - (time.monotonic() - self._last_io)
        if pause > 0:
            await asyncio.sleep(pause)
        await self._write(frame)

    async def handshake(self) -> None:
        """Run the verify handshake that must open every connection."""
        challenge = secrets.token_bytes(3)
        await self._write(build_verify_request(challenge))
        chunks = bytearray()
        try:
            async with asyncio.timeout(self._timing.verify_timeout):
                while True:
                    header = await self._read(S_FRAME_HEADER_LEN)
                    count, index, total, length = parse_s_frame_header(header)
                    chunks += await self._read(length)
                    if index + 1 >= count or len(chunks) >= total:
                        break
        except TimeoutError as err:
            raise _NoAnswer("no reply to the handshake") from err
        self.verify = parse_verify_reply(bytes(chunks))
        if self.verify.check != expected_verify_check(challenge):
            # Not fatal: the check lets an app tell a genuine controller from
            # something else, and nothing else would answer in this framing.
            _LOGGER.debug(
                "Handshake check byte was %#04x, expected %#04x",
                self.verify.check,
                expected_verify_check(challenge),
            )

    async def read_frame(self) -> tuple[int, bytes]:
        """Read one frame and return its command and plaintext body."""
        command, length = parse_frame_header(await self._read(HEADER_LEN))
        if command in SHORT_FORM_COMMANDS:
            return command, await self._read(length)
        digest_and_key = await self._read(DIGEST_AND_KEY_LEN)
        return command, decode_frame_payload(digest_and_key, await self._read(length))

    async def close(self) -> None:
        self._writer.close()
        try:
            async with asyncio.timeout(1):
                await self._writer.wait_closed()
        except (OSError, TimeoutError):
            pass


# ---------------------------------------------------------------------- #
# Translation to and from the cloud API's shape                            #
# ---------------------------------------------------------------------- #


def _u8(value: Any, default: int = 0) -> int:
    """Clamp a number from an effect payload into a byte."""
    if isinstance(value, bool):
        return int(value)
    if not isinstance(value, (int, float)):
        return default
    return max(0, min(255, int(value)))


def _optional_u8(payload: dict[str, Any], key: str) -> int | None:
    value = payload.get(key)
    return None if value is None else _u8(value)


def _pixels(segments: tuple[Segment, ...]) -> list[dict[str, Any]]:
    """Turn a pattern's segments into the cloud API's ``pixels`` list.

    An unused segment's colour bytes mean nothing, so they are reported as
    zero. That keeps a saved effect and the same pattern while it is running
    equal, whatever the controller left in the bytes it does not use.
    """
    return [
        {
            "index": index,
            "count": segment.count,
            "color": (segment.red << 16 | segment.green << 8 | segment.blue)
            if segment.count
            else 0,
            "disable": bool(segment.count) and segment.flag == 0,
        }
        for index, segment in enumerate(segments)
    ]


def _segments(pixels: Any) -> tuple[Segment, ...]:
    """Turn a cloud-shaped ``pixels`` list back into segments."""
    segments = []
    for pixel in pixels if isinstance(pixels, list) else []:
        if not isinstance(pixel, dict):
            segments.append(Segment(0))
            continue
        color = pixel.get("color")
        color = color if isinstance(color, int) and not isinstance(color, bool) else 0
        segments.append(
            Segment(
                count=_u8(pixel.get("count")),
                red=(color >> 16) & 0xFF,
                green=(color >> 8) & 0xFF,
                blue=color & 0xFF,
                flag=0 if pixel.get("disable") else 1,
            )
        )
    return tuple(segments)


def _effect_fields(effect: LibraryEntry | CurrentEffect) -> dict[str, Any]:
    """Describe an effect the way the cloud API does.

    The cloud numbers categories one lower than the controller. A built-in
    effect carries ``pixelLen`` and ``reverse``, a custom one its ``pixels``,
    and neither carries the other's: that difference is how the light entity
    tells the two kinds apart. A music effect is identified by its number
    alone, which is all the controller reports while one is running.
    """
    fields: dict[str, Any] = {"category": effect.category - 1, "mode": effect.mode}
    if effect.category == CATEGORY_MUSIC:
        if isinstance(effect, LibraryEntry):
            fields["brightness"] = effect.brightness
        return fields
    fields["speed"] = effect.speed
    fields["brightness"] = effect.brightness
    if effect.category == CATEGORY_CUSTOM:
        fields["pixels"] = _pixels(effect.segments)
    else:
        fields["pixelLen"] = effect.pixel_len
        fields["reverse"] = effect.reverse
    return fields


def _clock(hour: int, minute: int) -> dict[str, int]:
    return {"hours": hour, "minutes": minute}


def state_to_detail(state: SyncState) -> dict[str, Any]:
    """Describe a controller's state in the shape of the cloud's device detail.

    Blocks an older firmware's reply leaves out are left out here too, which
    the light entity already reads as "not known".
    """
    detail: dict[str, Any] = {
        "switchState": state.switch_state,
        "ic": state.ic_type,
        "colorOrder": state.channel_order,
        "ports": [
            {"id": index + 1, "start": start, "end": end}
            for index, (start, end) in enumerate(state.ports)
        ],
        "effects": [
            {"id": entry.effect_id, "name": entry.name, **_effect_fields(entry)}
            for entry in state.library
        ],
    }
    if state.current is not None:
        detail["currentEffect"] = _effect_fields(state.current)
    if state.combined_effect_ids is not None:
        detail["combinedEffect"] = {
            "effectIds": list(state.combined_effect_ids),
            "interval": state.combined_interval,
        }
    if state.daily is not None:
        detail["daily"] = [
            {
                "id": index,
                "enable": schedule.enabled,
                "effectId": schedule.effect_id,
                "repetition": schedule.repeat,
                "startTime": _clock(schedule.on_hour, schedule.on_minute),
                "endTime": _clock(schedule.off_hour, schedule.off_minute),
            }
            for index, schedule in enumerate(state.daily)
        ]
    if state.calendar is not None:
        detail["calendar"] = [
            {
                "id": entry.entry_id,
                "effectId": entry.effect_id,
                "startDate": {"month": entry.start_month, "day": entry.start_day},
                "endDate": {"month": entry.end_month, "day": entry.end_day},
                "startTime": _clock(entry.on_hour, entry.on_minute),
                "endTime": _clock(entry.off_hour, entry.off_minute),
            }
            for entry in state.calendar
        ]
    return detail


# ---------------------------------------------------------------------- #
# Client                                                                   #
# ---------------------------------------------------------------------- #


class TrimlightLocalApi:
    """Client for one Trimlight Edge controller on the local network.

    Offers the cloud client's control calls with the same signatures. The
    ``device_id`` they take is accepted for that reason only: this client is
    bound to a single controller.
    """

    def __init__(
        self,
        host: str,
        device_id: str,
        name: str,
        *,
        port: int = TCP_PORT,
        timing: LocalTiming | None = None,
        now: Callable[[], datetime] = dt_util.now,
    ) -> None:
        self.host = host
        self.device_id = device_id
        self.name = name
        self._port = port
        self._timing = timing or LocalTiming()
        self._now = now
        # One exchange with the controller at a time: a poll and a command
        # must not interleave on the wire, or open two connections.
        self._lock = asyncio.Lock()
        self._conn: _Connection | None = None
        self._idle_close: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------ #
    # Connection handling                                                  #
    # ------------------------------------------------------------------ #

    async def _connect(self) -> _Connection:
        where = f"{self.host}:{self._port}"
        try:
            async with asyncio.timeout(self._timing.connect_timeout):
                reader, writer = await asyncio.open_connection(self.host, self._port)
        except (OSError, TimeoutError) as err:
            raise TrimlightLocalConnectError(
                f"Cannot connect to the controller at {where}: {_describe(err)}"
            ) from err
        conn = _Connection(reader, writer, self._timing)
        try:
            await conn.handshake()
        except _NoAnswer as err:
            await conn.close()
            raise TrimlightLocalNoAnswerError(
                f"The controller at {where} accepted the connection but did not"
                " answer. It serves one app at a time, so this usually means"
                " the Trimlight app is open on another device"
            ) from err
        except (_ConnectionLost, ProtocolError) as err:
            await conn.close()
            raise TrimlightLocalConnectError(
                f"The device at {where} did not answer like a Trimlight Edge"
                f" controller: {_describe(err)}"
            ) from err
        await asyncio.sleep(self._timing.settle_after_verify)
        return conn

    async def _disconnect(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            await conn.close()

    async def _close_when_idle(self) -> None:
        await asyncio.sleep(self._timing.linger)
        async with self._lock:
            # Unless another exchange has taken the connection over since.
            if self._idle_close is asyncio.current_task():
                self._idle_close = None
                await self._disconnect()

    async def _run[T](
        self, exchange: Callable[[_Connection], Awaitable[T]], *, keep_open: bool
    ) -> T:
        """Run one exchange with the controller, connecting if need be.

        ``keep_open`` leaves the connection up for a moment afterwards for a
        command that may follow; a poll gives the controller back at once.
        """
        async with self._lock:
            if self._idle_close is not None:
                self._idle_close.cancel()
                self._idle_close = None
            try:
                return await self._run_locked(exchange)
            finally:
                if self._conn is not None:
                    if keep_open:
                        self._idle_close = asyncio.create_task(
                            self._close_when_idle()
                        )
                    else:
                        await self._disconnect()

    async def _run_locked[T](
        self, exchange: Callable[[_Connection], Awaitable[T]]
    ) -> T:
        reused = self._conn is not None
        while True:
            if self._conn is None:
                self._conn = await self._connect()
            try:
                return await exchange(self._conn)
            except _ConnectionLost as err:
                await self._disconnect()
                if reused:
                    # A connection kept from the previous command had gone
                    # away in the meantime; that says nothing about this one.
                    reused = False
                    continue
                raise TrimlightLocalConnectError(
                    f"Lost the connection to the controller at {self.host}:"
                    f" {_describe(err)}"
                ) from err
            except _NoAnswer as err:
                await self._disconnect()
                raise TrimlightLocalNoAnswerError(
                    f"The controller at {self.host} stopped answering:"
                    f" {_describe(err)}"
                ) from err
            except ProtocolError as err:
                await self._disconnect()
                raise TrimlightApiError(
                    f"Unexpected data from the controller at {self.host}:"
                    f" {_describe(err)}"
                ) from err

    async def async_close(self) -> None:
        """Close any connection left open after a command."""
        if self._idle_close is not None:
            self._idle_close.cancel()
            self._idle_close = None
        async with self._lock:
            await self._disconnect()

    # ------------------------------------------------------------------ #
    # Exchanges                                                            #
    # ------------------------------------------------------------------ #

    async def _sync(self, conn: _Connection) -> SyncState:
        """Ask the controller for its whole state.

        Asked again when unanswered: a controller drops the odd request, and
        a dropped one never gets a late answer.
        """
        timing = self._timing
        for attempt in range(1, timing.sync_attempts + 1):
            await conn.send(
                passthrough_frame(SUB_SYNC, sync_request_data(self._now()))
            )
            try:
                async with asyncio.timeout(timing.sync_timeout):
                    while True:
                        command, body = await conn.read_frame()
                        if command != CMD_PASSTHROUGH:
                            continue
                        sub, data = parse_passthrough(body)
                        if sub == SUB_SYNC:
                            break
            except TimeoutError:
                _LOGGER.debug(
                    "No sync reply from %s (attempt %d/%d)",
                    self.host,
                    attempt,
                    timing.sync_attempts,
                )
                continue
            try:
                state = parse_sync(data)
            except ProtocolError:
                # The one place a firmware this was not written against would
                # show itself, and the bytes are what it takes to fix it.
                _LOGGER.debug(
                    "Sync reply from %s that does not decode: %s",
                    self.host,
                    data.hex(),
                )
                raise
            _LOGGER.debug(
                "Sync from %s: switchState=%s, %d saved effect(s), current=%s",
                self.host,
                state.switch_state,
                len(state.library),
                state.current,
            )
            conn.state = state
            return state
        raise _NoAnswer(f"no reply to {timing.sync_attempts} sync requests")

    async def _command(
        self,
        conn: _Connection,
        what: str,
        frame: Callable[[SyncState | None], bytes],
        applied: Callable[[SyncState], bool],
        *,
        settle: float,
    ) -> SyncState:
        """Send a command until a sync shows it took effect.

        ``frame`` builds the command from the state last read back, or None
        on the first attempt, so a retry can account for what a half-applied
        earlier attempt left behind.
        """
        attempts = self._timing.command_attempts
        state: SyncState | None = None
        for attempt in range(1, attempts + 1):
            await conn.send(frame(state))
            await asyncio.sleep(settle)
            state = await self._sync(conn)
            if applied(state):
                _LOGGER.debug("%s on %s (attempt %d)", what, self.host, attempt)
                return state
            _LOGGER.debug(
                "%s on %s did not take (attempt %d/%d)",
                what,
                self.host,
                attempt,
                attempts,
            )
        raise TrimlightApiError(
            f"The controller at {self.host} did not apply the command"
            f" ({what}) in {attempts} attempts"
        )

    # ------------------------------------------------------------------ #
    # The calls the cloud client offers                                    #
    # ------------------------------------------------------------------ #

    async def get_device(self, device_id: str | None = None) -> dict[str, Any]:
        """Return the controller's state in the cloud's device-detail shape."""

        async def exchange(conn: _Connection) -> dict[str, Any]:
            state = await self._sync(conn)
            return {
                "deviceId": self.device_id,
                "name": self.name,
                "connectivity": 1,
                "fwVersionName": conn.verify.firmware_name
                or f"MCU {state.mcu_version}",
                **state_to_detail(state),
            }

        return await self._run(exchange, keep_open=False)

    async def set_switch_state(self, device_id: str, state: int) -> None:
        """Set the switch state: 0=off, 1=manual, 2=timer."""

        async def exchange(conn: _Connection) -> None:
            await self._command(
                conn,
                f"set switch state {state}",
                lambda _: passthrough_frame(SUB_SET_SWITCH_STATE, bytes((state,))),
                lambda synced: synced.switch_state == state,
                settle=self._timing.command_settle,
            )

        await self._run(exchange, keep_open=True)

    async def view_effect(self, device_id: str, effect_id: int) -> None:
        """Show a saved effect by its id."""

        def showing(synced: SyncState) -> bool:
            entry = synced.entry(effect_id)
            if entry is None:
                raise TrimlightApiError(
                    f"Effect {effect_id} is not saved on the controller",
                    code=LOCAL_ERROR_NO_SUCH_EFFECT,
                )
            return shows_entry(synced.current, entry)

        async def exchange(conn: _Connection) -> None:
            await self._command(
                conn,
                f"show effect {effect_id}",
                lambda _: passthrough_frame(SUB_SHOW_EFFECT, bytes((effect_id,))),
                showing,
                settle=self._timing.command_settle,
            )

        await self._run(exchange, keep_open=True)

    async def save_effect(
        self, device_id: str, effect_payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Save (create or update) an effect on the controller.

        Takes the cloud API's payload: ``id`` -1 creates an effect, an
        existing id updates that one. Returns the saved effect's id.

        An update starts from the bytes the controller holds and changes only
        what the payload changes; when that changes nothing, nothing is
        written.
        """

        async def exchange(conn: _Connection) -> dict[str, Any]:
            # A save usually follows a power-on on the same connection, whose
            # read-back is the saved effects as they stand; no need to ask
            # for them again.
            state = conn.state or await self._sync(conn)
            effect_id = effect_payload.get("id", -1)
            if effect_id is None or effect_id == -1:
                wanted = self._new_entry(state, effect_payload)
            else:
                wanted = self._changed_entry(state, effect_id, effect_payload)
                if wanted is None:
                    return {"id": effect_id}
            saved_id = wanted[0]

            def frame(synced: SyncState | None) -> bytes:
                # "Add" for an id the controller does not hold, "modify" for
                # one it does: an add whose result could not be read back may
                # have landed all the same.
                exists = (synced or state).entry(saved_id) is not None
                return passthrough_frame(
                    SUB_MODIFY_EFFECT if exists else SUB_ADD_EFFECT, wanted
                )

            def stored(synced: SyncState) -> bool:
                entry = synced.entry(saved_id)
                return entry is not None and entry.raw == wanted

            await self._command(
                conn,
                f"save effect {saved_id}",
                frame,
                stored,
                settle=self._timing.library_settle,
            )
            return {"id": saved_id}

        return await self._run(exchange, keep_open=True)

    def _new_entry(self, state: SyncState, payload: dict[str, Any]) -> bytes:
        """Build a new saved effect from a cloud-shaped payload."""
        effect_id = unused_effect_id(state)
        if effect_id is None:
            raise TrimlightApiError(
                f"The controller already holds {MAX_LIBRARY_ENTRIES} saved"
                " effects, the most it takes. Delete one in the Trimlight app",
                code=LOCAL_ERROR_LIBRARY_FULL,
            )
        custom = "pixels" in payload
        return build_library_entry(
            effect_id=effect_id,
            name=str(payload.get("name") or ""),
            category=CATEGORY_CUSTOM if custom else CATEGORY_BUILTIN,
            mode=_u8(payload.get("mode")),
            speed=_u8(payload.get("speed"), 127),
            brightness=_u8(payload.get("brightness"), 255),
            pixel_len=_u8(payload.get("pixelLen")),
            reverse=_u8(payload.get("reverse")),
            segments=_segments(payload.get("pixels")),
            segment_size=state.segment_size,
        )

    def _changed_entry(
        self, state: SyncState, effect_id: Any, payload: dict[str, Any]
    ) -> bytes | None:
        """Return a saved effect's new bytes, or None if nothing would change."""
        entry = state.entry(effect_id) if isinstance(effect_id, int) else None
        if entry is None:
            raise TrimlightApiError(
                f"Effect {effect_id} is not saved on the controller",
                code=LOCAL_ERROR_NO_SUCH_EFFECT,
            )
        name = payload.get("name")
        wanted = patch_library_entry(
            entry,
            state.segment_size,
            name=name if isinstance(name, str) else None,
            mode=_optional_u8(payload, "mode"),
            speed=_optional_u8(payload, "speed"),
            brightness=_optional_u8(payload, "brightness"),
            pixel_len=_optional_u8(payload, "pixelLen"),
            reverse=_optional_u8(payload, "reverse"),
            segments=_segments(payload["pixels"]) if "pixels" in payload else None,
        )
        return None if wanted == entry.raw else wanted


# ---------------------------------------------------------------------- #
# Discovery                                                                #
# ---------------------------------------------------------------------- #


@dataclass(frozen=True)
class DiscoveredController:
    """A controller that answered a discovery request."""

    host: str
    device_code: str
    name: str


class _DiscoveryProtocol(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.found: dict[str, DiscoveredController] = {}

    def datagram_received(self, data: bytes, addr: tuple[Any, ...]) -> None:
        reply = parse_discovery_reply(data)
        if reply is not None:
            host = addr[0]
            self.found.setdefault(
                host, DiscoveredController(host, reply.device_code, reply.name)
            )

    def error_received(self, exc: Exception) -> None:
        _LOGGER.debug("Discovery socket error: %s", _describe(exc))


async def async_discover(
    targets: Iterable[str],
    *,
    wait: float = 2.0,
    request_port: int = DISCOVERY_PORT,
    listen_port: int = DISCOVERY_REPLY_PORT,
) -> list[DiscoveredController]:
    """Ask the controllers at ``targets`` to identify themselves.

    ``targets`` are broadcast addresses to find controllers, or one
    controller's own address to learn its code and name. Best effort: it
    returns whatever answered within ``wait`` seconds, and nothing at all
    where broadcasts do not get through (another subnet, some containers).

    Controllers send their replies to a fixed port rather than back to the
    sender's, so that port is listened on. If something else already holds
    it, any free port is tried instead, on the chance the reply follows.
    """
    loop = asyncio.get_running_loop()
    protocol = _DiscoveryProtocol()
    transport: asyncio.DatagramTransport | None = None
    for port in (listen_port, 0):
        try:
            transport, _ = await loop.create_datagram_endpoint(
                lambda: protocol,
                family=socket.AF_INET,
                # Replies have to be received on whichever interface the
                # controller is reached through.
                local_addr=("0.0.0.0", port),  # noqa: S104
                allow_broadcast=True,
            )
            break
        except OSError as err:
            _LOGGER.debug(
                "Cannot listen for discovery replies on UDP port %s: %s",
                port,
                _describe(err),
            )
    if transport is None:
        return []
    targets = list(targets)
    try:
        for _ in range(2):
            for target in targets:
                transport.sendto(DISCOVERY_REQUEST, (target, request_port))
            await asyncio.sleep(wait / 2)
    finally:
        transport.close()
    return list(protocol.found.values())
