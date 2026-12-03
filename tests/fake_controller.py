"""A stand-in for a Trimlight Edge controller on the local network.

Speaks the controller's side of the local protocol over a real loopback
socket, and reproduces the behaviours that the client has to cope with: it
acknowledges no command, can be told to drop requests, and can play a
controller that is busy with another app (accepts the connection, answers
nothing).

The state it serves is kept as the raw bytes a controller would send, built
here by hand rather than with the integration's own encoders wherever a test
needs to know the client got the layout right.
"""

from __future__ import annotations

import asyncio

from custom_components.trimlight.local_protocol import (
    CMD_PASSTHROUGH,
    DIGEST_AND_KEY_LEN,
    HEADER_LEN,
    LIBRARY_BASE_LEN,
    MAGIC,
    S_FRAME_HEADER_LEN,
    build_frame,
    decode_frame_payload,
    expected_verify_check,
    parse_frame_header,
    parse_passthrough,
    passthrough,
    verify_b64_decode,
    verify_b64_encode,
)

SUB_SWITCH = 0x02
SUB_SHOW = 0x04
SUB_MODIFY = 0x0E
SUB_ADD = 0x0F
SUB_SYNC = 0x15

# The documented end of a real controller's sync reply: AUX music input, red,
# length 70, all four ports on, no lightning, no overlays, automatic time,
# 2026-11-08 19:50:45, and a last byte that is probably the weekday.
TAIL = bytes.fromhex("02ff0000460f0000001a0b0813322d00")


def name_field(name: str, pad: int = 0x00) -> bytes:
    """Return a 25-byte effect name field."""
    raw = name.encode("latin-1")
    return raw + b"\x00" + bytes([pad]) * (24 - len(raw))


def segments(*lit: tuple[int, int, int, int], size: int = 5) -> bytes:
    """Return 30 segments, the given ones first and unused ones after."""
    out = bytearray()
    for index in range(30):
        count, red, green, blue = lit[index] if index < len(lit) else (0, 0, 0, 0)
        out += bytes((count, red, green, blue))
        if size == 5:
            out.append(1)
    return bytes(out)


def builtin_entry(effect_id, name, *, mode, speed=100, brightness=255, pixel_len=10, reverse=0):
    """Return the 32 bytes of a saved built-in effect."""
    return bytes((effect_id,)) + name_field(name) + bytes(
        (1, mode, speed, brightness, pixel_len, reverse)
    )


def custom_entry(effect_id, name, *lit, mode=0, speed=127, brightness=255, size=5, pad=0x00):
    """Return the bytes of a saved custom pattern."""
    return (
        bytes((effect_id,))
        + name_field(name, pad)
        + bytes((2, mode, speed, brightness, 0, 0))
        + segments(*lit, size=size)
    )


def music_entry(effect_id, name, *, mode, brightness=255):
    """Return the 33 bytes of a saved music effect."""
    return bytes((effect_id,)) + name_field(name) + bytes(
        (3, mode, 0, brightness, 0, 0, 0x2A)
    )


class FakeController:
    """A controller serving one configuration over loopback TCP."""

    def __init__(self, *, segment_size: int = 5, mcu_version: int = 0x1042) -> None:
        self.segment_size = segment_size
        self.mcu_version = mcu_version
        self.switch_state = 1
        self.library: list[bytes] = [
            custom_entry(1, "NEW YEAR", (1, 0xDD, 0x64, 0x14), size=segment_size),
            custom_entry(
                2,
                "INDEPENDENCE DAY",
                (5, 0xFF, 0, 0),
                (5, 0xFF, 0xFF, 0xFF),
                (5, 0, 0, 0xFF),
                size=segment_size,
            ),
            builtin_entry(3, "RAINBOW", mode=7),
        ]
        self.combined = bytes((2, 1, 2, 5))  # effects 1 and 2, 5 minutes each
        self.calendar: list[bytes] = [bytes.fromhex("09090c1401 05101e1700")]
        self.daily = bytes((1, 1, 1, 18, 0, 23, 0)) + bytes((0, 2, 1, 6, 0, 7, 0))
        self.current = bytes()
        self.show(1)
        self.tail = TAIL

        # Behaviour a test can switch on.
        self.silent = False  # busy with another app: connect, but never answer
        self.drop_next = 0  # ignore this many requests, whatever they are
        self.drop_subs: list[int] = []  # ignore the next request of each sub
        self.ignore_subs: set[int] = set()  # ignore every request of these subs
        self.split_replies = False  # send a sync reply in several TCP writes
        self.garbage_reply = False  # answer a sync with bytes that are no frame

        # What a test can look at afterwards.
        self.received: list[tuple[int, bytes]] = []
        self.connections = 0
        self.open_connections = 0

        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self.port = 0

    # ------------------------------------------------------------------ #
    # State                                                                #
    # ------------------------------------------------------------------ #

    def entry(self, effect_id: int) -> bytes | None:
        return next((raw for raw in self.library if raw[0] == effect_id), None)

    def show(self, effect_id: int) -> None:
        """Make a saved effect the current one, as showing it does."""
        raw = self.entry(effect_id)
        if raw is None:
            return
        category = raw[26]
        if category == 3:
            self.current = bytes((3, raw[27]))
        else:
            self.current = raw[26:32] + raw[LIBRARY_BASE_LEN:]

    def sent(self, sub: int) -> list[bytes]:
        """Return the data of every request received with this sub-command."""
        return [data for received, data in self.received if received == sub]

    def sync_data(self) -> bytes:
        ports = bytes.fromhex("0001004c" "004d005c" "00000000" "00000000")
        return (
            bytes((self.switch_state, 0, 0))
            + ports
            + self.mcu_version.to_bytes(2, "big")
            + bytes((8, len(self.library)))
            + b"".join(self.library)
            + self.combined
            + bytes((len(self.calendar),))
            + b"".join(self.calendar)
            + self.daily
            + self.current
            + self.tail
        )

    # ------------------------------------------------------------------ #
    # Serving                                                              #
    # ------------------------------------------------------------------ #

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        for writer in list(self._writers):
            writer.close()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    def drop_connections(self) -> None:
        """Close every open connection from the controller's end."""
        for writer in list(self._writers):
            writer.close()

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.connections += 1
        self.open_connections += 1
        self._writers.add(writer)
        try:
            if self.silent:
                await reader.read()
                return
            await self._handshake(reader, writer)
            while True:
                command, length = parse_frame_header(await reader.readexactly(HEADER_LEN))
                digest_and_key = await reader.readexactly(DIGEST_AND_KEY_LEN)
                body = decode_frame_payload(
                    digest_and_key, await reader.readexactly(length)
                )
                if command == CMD_PASSTHROUGH:
                    await self._passthrough(writer, *parse_passthrough(body))
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self.open_connections -= 1
            self._writers.discard(writer)
            writer.close()

    async def _handshake(self, reader, writer) -> None:
        header = await reader.readexactly(S_FRAME_HEADER_LEN)
        challenge = verify_b64_decode(await reader.readexactly(header[5]))
        reply = verify_b64_encode(
            bytes((expected_verify_check(challenge), 0x00, 0x0C, 4))
            + b"1.11"
            + self.mcu_version.to_bytes(2, "big")
        )
        writer.write(
            bytes((0x53, 1, 0)) + len(reply).to_bytes(2, "big") + bytes((len(reply),)) + reply
        )
        await writer.drain()

    async def _passthrough(self, writer, sub: int, data: bytes) -> None:
        self.received.append((sub, data))
        if self.drop_next:
            self.drop_next -= 1
            return
        if sub in self.drop_subs:
            self.drop_subs.remove(sub)
            return
        if sub in self.ignore_subs:
            return
        if sub == SUB_SYNC:
            await self._reply_sync(writer)
        elif sub == SUB_SWITCH:
            self.switch_state = data[0]
        elif sub == SUB_SHOW:
            self.show(data[0])
        elif sub == SUB_MODIFY:
            if self.entry(data[0]) is not None:
                self.library = [data if raw[0] == data[0] else raw for raw in self.library]
        elif sub == SUB_ADD and self.entry(data[0]) is None:
            self.library = sorted([*self.library, data], key=lambda raw: raw[0])

    async def _reply_sync(self, writer) -> None:
        if self.garbage_reply:
            writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
            await writer.drain()
            return
        frame = build_frame(CMD_PASSTHROUGH, passthrough(SUB_SYNC, self.sync_data()))
        assert frame[:6] == MAGIC
        if not self.split_replies:
            writer.write(frame)
            await writer.drain()
            return
        for start in range(0, len(frame), 100):
            writer.write(frame[start : start + 100])
            await writer.drain()
            await asyncio.sleep(0)
