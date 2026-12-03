"""Tests for the local client, against a simulated controller.

The controller runs on a real loopback socket (see ``fake_controller``), so
these cover the connection handling as well as the bytes: the handshake,
replies arriving in pieces, requests the controller drops, and a controller
that is busy with another app.
"""

import asyncio
import socket
from datetime import datetime

import pytest

from custom_components.trimlight.api import TrimlightApiError
from custom_components.trimlight.const import (
    LOCAL_ERROR_LIBRARY_FULL,
    LOCAL_ERROR_NO_SUCH_EFFECT,
)
from custom_components.trimlight.light import (
    _match_running_effect,
    _running_color,
    _timer_schedule_is_on,
)
from custom_components.trimlight.local import (
    LocalTiming,
    TrimlightLocalApi,
    TrimlightLocalConnectError,
    TrimlightLocalNoAnswerError,
    async_discover,
)

from .fake_controller import (
    SUB_ADD,
    SUB_MODIFY,
    SUB_SHOW,
    SUB_SWITCH,
    SUB_SYNC,
    FakeController,
    builtin_entry,
    custom_entry,
    music_entry,
)

# Loopback sockets are real sockets, which the Home Assistant test plugin
# blocks unless a test asks for them.
pytestmark = pytest.mark.usefixtures("socket_enabled")

# The pauses a real controller needs, shrunk so the tests run in moments.
FAST = LocalTiming(
    connect_timeout=1.0,
    verify_timeout=0.3,
    settle_after_verify=0.0,
    request_gap=0.0,
    sync_timeout=0.3,
    sync_attempts=3,
    command_settle=0.0,
    library_settle=0.0,
    command_attempts=3,
    linger=0.15,
)

NOW = datetime(2026, 12, 3, 21, 15, 30)  # a Thursday


@pytest.fixture
async def controller():
    fake = FakeController()
    await fake.start()
    yield fake
    await fake.stop()


@pytest.fixture
async def api(controller):
    client = TrimlightLocalApi(
        "127.0.0.1",
        "local_TL1",
        "Front House",
        port=controller.port,
        timing=FAST,
        now=lambda: NOW,
    )
    yield client
    await client.async_close()


async def _until(condition, wait=1.0):
    """Wait for something the other end of a socket does in its own time."""
    async with asyncio.timeout(wait):
        # The condition is the simulated controller's own bookkeeping, which
        # has no event to wait on.
        while not condition():  # noqa: ASYNC110
            await asyncio.sleep(0.005)


# ---------------------------------------------------------------------- #
# Reading state                                                            #
# ---------------------------------------------------------------------- #


async def test_get_device_reports_state_in_the_cloud_shape(api, controller):
    detail = await api.get_device()

    assert detail["deviceId"] == "local_TL1"
    assert detail["name"] == "Front House"
    assert detail["connectivity"] == 1
    assert detail["switchState"] == 1
    assert detail["fwVersionName"] == "1.11.4162"
    assert detail["ports"][:2] == [
        {"id": 1, "start": 1, "end": 76},
        {"id": 2, "start": 77, "end": 92},
    ]

    new_year, independence, rainbow = detail["effects"]
    # A custom effect, numbered and shaped as the cloud reports one.
    assert new_year == {
        "id": 1,
        "name": "NEW YEAR",
        "category": 1,
        "mode": 0,
        "speed": 127,
        "brightness": 255,
        "pixels": [
            {"index": 0, "count": 1, "color": 0xDD6414, "disable": False},
            *[
                {"index": i, "count": 0, "color": 0, "disable": False}
                for i in range(1, 30)
            ],
        ],
    }
    assert [p["color"] for p in independence["pixels"][:3]] == [
        0xFF0000,
        0xFFFFFF,
        0x0000FF,
    ]
    # A built-in effect carries pixelLen and reverse instead of pixels.
    assert rainbow == {
        "id": 3,
        "name": "RAINBOW",
        "category": 0,
        "mode": 7,
        "speed": 100,
        "brightness": 255,
        "pixelLen": 10,
        "reverse": 0,
    }

    assert detail["combinedEffect"] == {"effectIds": [1, 2], "interval": 5}
    assert detail["daily"] == [
        {
            "id": 0,
            "enable": True,
            "effectId": 1,
            "repetition": 1,
            "startTime": {"hours": 18, "minutes": 0},
            "endTime": {"hours": 23, "minutes": 0},
        },
        {
            "id": 1,
            "enable": False,
            "effectId": 2,
            "repetition": 1,
            "startTime": {"hours": 6, "minutes": 0},
            "endTime": {"hours": 7, "minutes": 0},
        },
    ]
    assert detail["calendar"] == [
        {
            "id": 9,
            "effectId": 9,
            "startDate": {"month": 12, "day": 20},
            "endDate": {"month": 1, "day": 5},
            "startTime": {"hours": 16, "minutes": 30},
            "endTime": {"hours": 23, "minutes": 0},
        }
    ]


async def test_light_entity_logic_reads_local_state(api, controller):
    """What the light entity derives from cloud data, it derives from this."""
    detail = await api.get_device()

    running = _match_running_effect(detail["currentEffect"], detail["effects"])
    assert running["name"] == "NEW YEAR"
    assert _running_color(detail["currentEffect"]) == 0xDD6414
    # The daily timer runs 18:00 to 23:00 every day.
    assert _timer_schedule_is_on(detail, NOW) is True
    assert _timer_schedule_is_on(detail, NOW.replace(hour=12)) is False


@pytest.mark.parametrize(
    ("effect_id", "name"), [(2, "INDEPENDENCE DAY"), (3, "RAINBOW"), (8, "PARTY")]
)
async def test_running_effect_is_matched_for_every_kind(api, controller, effect_id, name):
    controller.library.append(music_entry(8, "PARTY", mode=17))
    controller.show(effect_id)

    detail = await api.get_device()

    running = _match_running_effect(detail["currentEffect"], detail["effects"])
    assert running["name"] == name


async def test_unused_segment_bytes_do_not_hide_the_running_effect(api, controller):
    """Junk a controller keeps in a pattern's unused segments means nothing."""
    raw = bytearray(controller.entry(1))
    raw[37:42] = bytes((0, 7, 7, 7, 0))
    controller.library[0] = bytes(raw)

    detail = await api.get_device()

    running = _match_running_effect(detail["currentEffect"], detail["effects"])
    assert running["name"] == "NEW YEAR"


async def test_a_poll_gives_the_controller_back_at_once(api, controller):
    """Holding the connection would lock the Trimlight app out."""
    await api.get_device()
    await _until(lambda: controller.open_connections == 0)
    assert controller.connections == 1


async def test_sync_sets_the_controller_clock(api, controller):
    await api.get_device()
    # year, month, day, weekday (Monday = 1), hour, minute, second
    assert controller.sent(SUB_SYNC) == [bytes((26, 12, 3, 4, 21, 15, 30))]


async def test_reply_arriving_in_pieces_is_put_together(api, controller):
    controller.split_replies = True
    detail = await api.get_device()
    assert len(detail["effects"]) == 3


async def test_unanswered_sync_is_asked_again(api, controller):
    controller.drop_next = 2
    detail = await api.get_device()
    assert detail["switchState"] == 1
    assert len(controller.sent(SUB_SYNC)) == 3


async def test_older_firmware_reply_without_schedules(api, controller):
    controller.combined = b""
    controller.calendar = []
    controller.daily = b""
    controller.current = b""
    controller.tail = b""
    # Without a calendar there is no count byte for it either.
    controller.sync_data = lambda: FakeController.sync_data(controller)[:-1]

    detail = await api.get_device()

    assert len(detail["effects"]) == 3
    for missing in ("currentEffect", "combinedEffect", "daily", "calendar"):
        assert missing not in detail


# ---------------------------------------------------------------------- #
# Failures                                                                 #
# ---------------------------------------------------------------------- #


async def test_controller_busy_with_another_app(api, controller):
    controller.silent = True
    with pytest.raises(TrimlightLocalNoAnswerError, match="one app at a time"):
        await api.get_device()
    await _until(lambda: controller.open_connections == 0)


async def test_controller_that_stops_answering_after_the_handshake(api, controller):
    controller.ignore_subs.add(SUB_SYNC)
    with pytest.raises(TrimlightLocalNoAnswerError):
        await api.get_device()
    assert len(controller.sent(SUB_SYNC)) == 3
    await _until(lambda: controller.open_connections == 0)


async def test_nothing_listening_at_the_address(controller):
    port = controller.port
    await controller.stop()
    api = TrimlightLocalApi("127.0.0.1", "x", "x", port=port, timing=FAST)
    with pytest.raises(TrimlightLocalConnectError, match="Cannot connect"):
        await api.get_device()


async def test_something_else_listening_at_the_address():
    async def not_a_controller(reader, writer):
        await reader.read(10)
        writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(not_a_controller, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    api = TrimlightLocalApi("127.0.0.1", "x", "x", port=port, timing=FAST)
    try:
        with pytest.raises(TrimlightLocalConnectError, match="did not answer like"):
            await api.get_device()
    finally:
        server.close()
        await server.wait_closed()


async def test_reply_that_is_no_frame(api, controller):
    controller.garbage_reply = True
    with pytest.raises(TrimlightApiError, match="Unexpected data"):
        await api.get_device()


async def test_errors_are_the_kind_the_light_entity_handles(api, controller):
    """Every failure is a TrimlightApiError with no result code.

    The entity reads a missing code as "nothing came back", which is what
    decides whether a turn-on may have reached the controller anyway.
    """
    controller.silent = True
    with pytest.raises(TrimlightApiError) as excinfo:
        await api.set_switch_state("local_TL1", 1)
    assert excinfo.value.code is None


# ---------------------------------------------------------------------- #
# Switching on and off                                                     #
# ---------------------------------------------------------------------- #


async def test_set_switch_state(api, controller):
    await api.set_switch_state("local_TL1", 0)
    assert controller.switch_state == 0
    assert controller.sent(SUB_SWITCH) == [b"\x00"]


async def test_dropped_command_is_sent_again(api, controller):
    """A controller acknowledges nothing, so the result is read back."""
    controller.drop_subs = [SUB_SWITCH]
    await api.set_switch_state("local_TL1", 0)
    assert controller.switch_state == 0
    assert controller.sent(SUB_SWITCH) == [b"\x00", b"\x00"]


async def test_command_that_never_takes_fails(api, controller):
    controller.ignore_subs.add(SUB_SWITCH)
    with pytest.raises(TrimlightApiError, match="did not apply") as excinfo:
        await api.set_switch_state("local_TL1", 0)
    assert excinfo.value.code is None
    assert len(controller.sent(SUB_SWITCH)) == 3
    assert controller.switch_state == 1


async def test_power_on_is_sent_even_when_already_on(api, controller):
    """The light entity relies on a turn-on always reaching the controller."""
    assert controller.switch_state == 1
    await api.set_switch_state("local_TL1", 1)
    assert controller.sent(SUB_SWITCH) == [b"\x01"]


# ---------------------------------------------------------------------- #
# Showing an effect                                                        #
# ---------------------------------------------------------------------- #


async def test_view_effect(api, controller):
    await api.view_effect("local_TL1", 2)
    assert controller.sent(SUB_SHOW) == [b"\x02"]
    detail = await api.get_device()
    running = _match_running_effect(detail["currentEffect"], detail["effects"])
    assert running["name"] == "INDEPENDENCE DAY"


async def test_view_effect_dropped_once_is_sent_again(api, controller):
    controller.drop_subs = [SUB_SHOW]
    await api.view_effect("local_TL1", 3)
    assert controller.sent(SUB_SHOW) == [b"\x03", b"\x03"]


async def test_view_effect_that_is_not_saved(api, controller):
    with pytest.raises(TrimlightApiError) as excinfo:
        await api.view_effect("local_TL1", 42)
    assert excinfo.value.code == LOCAL_ERROR_NO_SUCH_EFFECT


async def test_view_effect_notices_the_same_pattern_at_an_old_brightness(api, controller):
    """A re-saved brightness only shows once the effect is shown again.

    So "already showing this effect" must not pass for "showing it as saved":
    here the first show is dropped and nothing else would have told.
    """
    raw = bytearray(controller.entry(1))
    raw[29] = 90
    controller.library[0] = bytes(raw)
    controller.drop_subs = [SUB_SHOW]

    await api.view_effect("local_TL1", 1)

    assert len(controller.sent(SUB_SHOW)) == 2
    assert controller.current[3] == 90


# ---------------------------------------------------------------------- #
# Saving an effect                                                         #
# ---------------------------------------------------------------------- #

COLOR_PAYLOAD = {
    "id": -1,
    "name": "HA Color",
    "category": 1,
    "mode": 0,
    "speed": 127,
    "brightness": 200,
    "pixels": [
        {
            "index": i,
            "count": 1 if i == 0 else 0,
            "color": 0x00FF80 if i == 0 else 0,
            "disable": False,
        }
        for i in range(30)
    ],
}


async def test_save_new_effect_takes_the_first_free_id(api, controller):
    result = await api.save_effect("local_TL1", COLOR_PAYLOAD)

    assert result == {"id": 4}
    assert controller.sent(SUB_MODIFY) == []
    (sent,) = controller.sent(SUB_ADD)
    assert sent == custom_entry(4, "HA Color", (1, 0x00, 0xFF, 0x80), brightness=200)
    assert controller.entry(4) == sent


async def test_save_new_effect_fills_a_gap_in_the_ids(api, controller):
    controller.library.pop(1)  # effect 2
    assert await api.save_effect("local_TL1", COLOR_PAYLOAD) == {"id": 2}


async def test_save_new_effect_on_older_firmware_uses_four_byte_segments():
    controller = FakeController(segment_size=4, mcu_version=18)
    await controller.start()
    api = TrimlightLocalApi("127.0.0.1", "x", "x", port=controller.port, timing=FAST)
    try:
        await api.save_effect("x", COLOR_PAYLOAD)
        (sent,) = controller.sent(SUB_ADD)
        assert len(sent) == 152
        assert sent == custom_entry(
            4, "HA Color", (1, 0x00, 0xFF, 0x80), brightness=200, size=4
        )
    finally:
        await api.async_close()
        await controller.stop()


async def test_save_brightness_changes_that_byte_alone(api, controller):
    """An update starts from the controller's bytes, whatever they hold."""
    raw = bytearray(custom_entry(1, "NEW YEAR", (1, 0xDD, 0x64, 0x14), pad=0xFF))
    raw[37:42] = bytes((0, 7, 7, 7, 0))
    controller.library[0] = bytes(raw)
    effect = (await api.get_device())["effects"][0]

    result = await api.save_effect("local_TL1", {**effect, "brightness": 64})

    assert result == {"id": 1}
    assert controller.sent(SUB_ADD) == []
    (sent,) = controller.sent(SUB_MODIFY)
    assert sent[29] == 64
    assert sent[:29] + sent[30:] == bytes(raw[:29] + raw[30:])


async def test_save_builtin_effect_brightness(api, controller):
    effect = (await api.get_device())["effects"][2]
    await api.save_effect("local_TL1", {**effect, "brightness": 30})
    assert controller.entry(3) == builtin_entry(3, "RAINBOW", mode=7, brightness=30)


async def test_save_new_colour_into_an_existing_slot(api, controller):
    await api.save_effect("local_TL1", {**COLOR_PAYLOAD, "id": 1, "name": "NEW YEAR"})
    assert controller.entry(1) == custom_entry(
        1, "NEW YEAR", (1, 0x00, 0xFF, 0x80), brightness=200
    )


async def test_save_that_changes_nothing_writes_nothing(api, controller):
    effect = (await api.get_device())["effects"][0]
    assert await api.save_effect("local_TL1", dict(effect)) == {"id": 1}
    assert controller.sent(SUB_MODIFY) == []
    assert controller.sent(SUB_ADD) == []


async def test_save_to_an_effect_that_is_gone(api, controller):
    """The code is what tells the entity its cached colour slot is stale."""
    with pytest.raises(TrimlightApiError) as excinfo:
        await api.save_effect("local_TL1", {**COLOR_PAYLOAD, "id": 42})
    assert excinfo.value.code == LOCAL_ERROR_NO_SUCH_EFFECT
    assert controller.sent(SUB_MODIFY) == []


async def test_save_new_effect_when_the_library_is_full(api, controller):
    controller.library = [builtin_entry(i, f"E{i}", mode=1) for i in range(1, 61)]
    controller.show(1)
    with pytest.raises(TrimlightApiError, match="60 saved effects") as excinfo:
        await api.save_effect("local_TL1", COLOR_PAYLOAD)
    assert excinfo.value.code == LOCAL_ERROR_LIBRARY_FULL
    assert controller.sent(SUB_ADD) == []


async def test_dropped_save_is_sent_again(api, controller):
    controller.drop_subs = [SUB_ADD]
    assert await api.save_effect("local_TL1", COLOR_PAYLOAD) == {"id": 4}
    assert len(controller.sent(SUB_ADD)) == 2
    assert controller.entry(4) is not None


async def test_save_retries_as_an_update_once_the_effect_exists(api, controller):
    """An add that half-landed must not be added a second time.

    The controller here stores the new effect with a byte changed, so the
    read-back does not match; the retry has to modify effect 4, not add it.
    """
    real_passthrough = controller._passthrough

    async def corrupting(writer, sub, data):
        if sub == SUB_ADD:
            data = data[:29] + b"\x01" + data[30:]
        await real_passthrough(writer, sub, data)

    controller._passthrough = corrupting

    assert await api.save_effect("local_TL1", COLOR_PAYLOAD) == {"id": 4}

    assert len(controller.sent(SUB_ADD)) == 1
    assert len(controller.sent(SUB_MODIFY)) == 1
    assert controller.entry(4)[29] == 200


# ---------------------------------------------------------------------- #
# Connection reuse                                                         #
# ---------------------------------------------------------------------- #


async def test_commands_of_one_action_share_a_connection(api, controller):
    """Power on, save and show should not each pay for a handshake."""
    await api.set_switch_state("local_TL1", 1)
    result = await api.save_effect("local_TL1", COLOR_PAYLOAD)
    await api.view_effect("local_TL1", result["id"])
    assert controller.connections == 1
    # One read-back each. The save works from the power-on's read-back
    # instead of asking for the saved effects all over again.
    assert len(controller.sent(SUB_SYNC)) == 3


async def test_save_on_a_fresh_connection_reads_the_saved_effects_first(api, controller):
    await api.save_effect("local_TL1", COLOR_PAYLOAD)
    assert len(controller.sent(SUB_SYNC)) == 2


async def test_state_from_an_earlier_connection_is_not_reused(api, controller):
    """Once the connection is given back, another app may change anything."""
    await api.set_switch_state("local_TL1", 1)
    await _until(lambda: controller.open_connections == 0)
    controller.library.append(custom_entry(4, "MADE IN THE APP", (1, 1, 1, 1)))

    assert await api.save_effect("local_TL1", COLOR_PAYLOAD) == {"id": 5}


async def test_connection_is_given_back_shortly_after_a_command(api, controller):
    await api.set_switch_state("local_TL1", 1)
    assert controller.open_connections == 1
    await _until(lambda: controller.open_connections == 0)


async def test_a_poll_after_a_command_closes_the_connection(api, controller):
    await api.set_switch_state("local_TL1", 1)
    await api.get_device()
    await _until(lambda: controller.open_connections == 0, wait=0.1)
    assert controller.connections == 1


async def test_kept_connection_that_went_away_is_replaced(api, controller):
    await api.set_switch_state("local_TL1", 1)
    controller.drop_connections()
    await _until(lambda: controller.open_connections == 0)

    await api.set_switch_state("local_TL1", 0)

    assert controller.switch_state == 0
    assert controller.connections == 2


async def test_poll_and_command_do_not_interleave(api, controller):
    results = await asyncio.gather(
        api.get_device(),
        api.set_switch_state("local_TL1", 0),
        api.get_device(),
        api.view_effect("local_TL1", 2),
    )
    assert results[0]["switchState"] in (0, 1)
    assert controller.switch_state == 0
    assert controller.open_connections <= 1


async def test_close_drops_a_kept_connection(api, controller):
    await api.set_switch_state("local_TL1", 1)
    await api.async_close()
    await _until(lambda: controller.open_connections == 0, wait=0.1)


# ---------------------------------------------------------------------- #
# Discovery                                                                #
# ---------------------------------------------------------------------- #


def _reply(code: bytes, name: bytes) -> bytes:
    body = bytes((1, 0, len(code))) + code + bytes((len(name),)) + name
    return b"SPTECH\x06" + len(body).to_bytes(3, "big") + body


class _Responder(asyncio.DatagramProtocol):
    """Answers discovery requests the way a controller does: to a fixed port."""

    def __init__(self, reply_port: int, reply: bytes) -> None:
        self.reply_port = reply_port
        self.reply = reply
        self.requests: list[bytes] = []

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data, addr) -> None:
        self.requests.append(data)
        self.transport.sendto(self.reply, (addr[0], self.reply_port))


def _free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def test_discovery_finds_a_controller():
    loop = asyncio.get_running_loop()
    listen_port = _free_udp_port()
    responder = _Responder(listen_port, _reply(b"TL12345678", b"Front House"))
    transport, _ = await loop.create_datagram_endpoint(
        lambda: responder, local_addr=("127.0.0.1", 0)
    )
    request_port = transport.get_extra_info("sockname")[1]
    try:
        found = await async_discover(
            ["127.0.0.1"], wait=0.2, request_port=request_port, listen_port=listen_port
        )
    finally:
        transport.close()

    assert [(c.host, c.device_code, c.name) for c in found] == [
        ("127.0.0.1", "TL12345678", "Front House")
    ]
    assert responder.requests[0] == bytes.fromhex("53505445434806000000")


async def test_discovery_with_nothing_on_the_network():
    found = await async_discover(
        ["127.0.0.1"],
        wait=0.05,
        request_port=_free_udp_port(),
        listen_port=_free_udp_port(),
    )
    assert found == []


async def test_discovery_survives_its_reply_port_being_taken():
    """Another program on the reply port must not break setup."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as holder:
        holder.bind(("0.0.0.0", 0))  # noqa: S104
        taken = holder.getsockname()[1]
        found = await async_discover(
            ["127.0.0.1"], wait=0.05, request_port=_free_udp_port(), listen_port=taken
        )
    assert found == []


# ---------------------------------------------------------------------- #
# Odd but harmless things a controller may send                            #
# ---------------------------------------------------------------------- #


async def test_handshake_check_byte_mismatch_is_tolerated(api, controller):
    """The check byte is for the app's benefit; nothing here depends on it."""
    from custom_components.trimlight import local_protocol

    real = local_protocol.expected_verify_check
    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(
            "custom_components.trimlight.local.expected_verify_check",
            lambda challenge: real(challenge) ^ 0xFF,
        )
        detail = await api.get_device()
    assert detail["switchState"] == 1


async def test_heartbeat_reply_ahead_of_the_sync_reply_is_skipped(api, controller):
    """A short-form frame, with no MD5 or key, must not derail the reader."""
    real_reply = controller._reply_sync

    async def heartbeat_first(writer):
        writer.write(bytes.fromhex("5350544543480b00000100"))
        await real_reply(writer)

    controller._reply_sync = heartbeat_first
    detail = await api.get_device()
    assert len(detail["effects"]) == 3


async def test_sync_reply_that_does_not_decode_is_logged_in_full(api, controller, caplog):
    """The bytes are what it takes to support a firmware not seen before."""
    controller.sync_data = lambda: bytes((9, 9, 9)) + bytes(30)
    with caplog.at_level("DEBUG"), pytest.raises(TrimlightApiError, match="Unexpected data"):
        await api.get_device()
    assert "does not decode: 090909" in caplog.text


async def test_save_tolerates_a_malformed_pixel_list(api, controller):
    """A payload is built from polled data, which is not always well formed."""
    payload = {**COLOR_PAYLOAD, "pixels": [COLOR_PAYLOAD["pixels"][0], None, {"count": "x"}]}
    assert await api.save_effect("local_TL1", payload) == {"id": 4}
    assert controller.entry(4) == custom_entry(
        4, "HA Color", (1, 0x00, 0xFF, 0x80), brightness=200
    )
