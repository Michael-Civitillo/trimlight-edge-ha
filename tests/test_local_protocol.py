"""Tests for the wire format of the local protocol.

Expected bytes are written out by hand from the published protocol notes
rather than produced by the code under test, so a layout the encoder and the
decoder both get wrong the same way still fails here.
"""

import hashlib
from datetime import datetime

import pytest

from custom_components.trimlight.local_protocol import (
    CATEGORY_BUILTIN,
    CATEGORY_CUSTOM,
    DISCOVERY_REQUEST,
    CurrentEffect,
    ProtocolError,
    Segment,
    VerifyInfo,
    build_frame,
    build_library_entry,
    build_verify_request,
    decode_frame_payload,
    decode_name,
    encode_name,
    expected_verify_check,
    parse_discovery_reply,
    parse_frame_header,
    parse_library_entry,
    parse_passthrough,
    parse_s_frame_header,
    parse_sync,
    parse_verify_reply,
    passthrough,
    patch_library_entry,
    same_pattern,
    shows_entry,
    sync_request_data,
    unused_effect_id,
    verify_b64_decode,
    verify_b64_encode,
)

from .fake_controller import (
    TAIL,
    builtin_entry,
    custom_entry,
    music_entry,
    segments,
)

# ---------------------------------------------------------------------- #
# Verify handshake                                                         #
# ---------------------------------------------------------------------- #


def test_handshake_base64_uses_the_shuffled_alphabet():
    # 00 10 83 is "ABCD" in standard Base64: the first four characters of the
    # alphabet, so here the first four of the controller's.
    assert verify_b64_encode(bytes((0x00, 0x10, 0x83))) == b"0dY8"
    assert verify_b64_encode(b"\xff\xff\xff") == b"////"
    assert verify_b64_decode(b"0dY8") == bytes((0x00, 0x10, 0x83))


@pytest.mark.parametrize("size", range(1, 12))
def test_handshake_base64_round_trips_without_padding(size):
    data = bytes(range(7, 7 + size))
    encoded = verify_b64_encode(data)
    assert b"=" not in encoded
    assert verify_b64_decode(encoded) == data
    # A controller that does pad is read the same.
    assert verify_b64_decode(encoded + b"=" * (-len(encoded) % 4)) == data


def test_handshake_base64_rejects_other_text():
    with pytest.raises(ProtocolError):
        verify_b64_decode(b"not base64!")


def test_verify_request_is_one_s_frame():
    request = build_verify_request(bytes((0x00, 0x10, 0x83)))
    # 53, one frame, index 0, total length 4, this frame's length 4, the text.
    assert request == bytes.fromhex("530100000404") + b"0dY8"
    assert parse_s_frame_header(request[:6]) == (1, 0, 4, 4)


def test_s_frame_header_rejects_other_bytes():
    with pytest.raises(ProtocolError):
        parse_s_frame_header(b"HTTP/1")
    with pytest.raises(ProtocolError):
        parse_s_frame_header(b"\x53\x01")


def test_verify_check_byte():
    # ((0x12 ^ 0x56) << 2) ^ 0x34 = 0x110 ^ 0x34 = 0x124, low byte 0x24.
    assert expected_verify_check(bytes((0x12, 0x34, 0x56))) == 0x24


def test_verify_reply_from_the_documented_controller():
    """The real controller's reply decoded to 29 | 00 0c | 04 "1.11" | 10 42."""
    reply = verify_b64_encode(bytes.fromhex("29000c04312e31311042"))
    info = parse_verify_reply(reply)
    assert info == VerifyInfo(
        check=0x29, module_version=12, version_text="1.11", mcu_version=0x1042
    )
    # The cloud reports firmware as the module's text, then the MCU's version.
    assert info.firmware_name == "1.11.4162"


def test_verify_reply_may_carry_only_the_check_byte():
    info = parse_verify_reply(verify_b64_encode(b"\x29"))
    assert info.check == 0x29
    assert info.firmware_name is None


def test_verify_reply_must_not_be_empty():
    with pytest.raises(ProtocolError):
        parse_verify_reply(b"")


# ---------------------------------------------------------------------- #
# SPTECH frames                                                            #
# ---------------------------------------------------------------------- #


def test_frame_layout():
    body = bytes.fromhex("020001" "01")  # set switch state: manual
    frame = build_frame(0x04, body, key=0x5A)
    assert frame[:6] == b"SPTECH"
    assert frame[6] == 0x04
    assert frame[7:10] == bytes((0, 0, 4))  # 24-bit big-endian body length
    assert frame[10:26] == hashlib.md5(body).digest()  # noqa: S324
    assert frame[26] == 0x5A
    assert frame[27:] == bytes.fromhex("585a5b5b")  # each body byte XOR 5a
    assert len(frame) == 27 + len(body)


def test_frame_key_stays_within_what_the_app_sends():
    assert all(build_frame(0x04, b"\x00")[26] <= 254 for _ in range(300))


def test_frame_round_trip():
    body = bytes(range(200))
    frame = build_frame(0x04, body)
    assert parse_frame_header(frame[:10]) == (0x04, 200)
    assert decode_frame_payload(frame[10:27], frame[27:]) == body


def test_frame_with_a_bad_checksum_is_refused():
    frame = bytearray(build_frame(0x04, b"hello", key=1))
    frame[-1] ^= 0xFF
    with pytest.raises(ProtocolError):
        decode_frame_payload(bytes(frame[10:27]), bytes(frame[27:]))


def test_frame_header_rejects_other_bytes_and_absurd_lengths():
    with pytest.raises(ProtocolError):
        parse_frame_header(b"HTTP/1.1 4")
    with pytest.raises(ProtocolError):
        parse_frame_header(b"SPTECH\x04\xff\xff\xff")


def test_heartbeat_reply_header_as_seen_on_a_controller():
    """The controller answers 53 50 54 45 43 48 0b 00 00 01 00: no MD5, no key."""
    reply = bytes.fromhex("535054454348" "0b" "000001" "00")
    assert parse_frame_header(reply[:10]) == (0x0B, 1)


def test_passthrough_body():
    assert passthrough(0x0B, bytes((255, 0, 0))) == bytes.fromhex("0b0003ff0000")
    assert parse_passthrough(bytes.fromhex("150002aabb")) == (0x15, b"\xaa\xbb")


def test_passthrough_reply_shorter_than_it_declares_is_refused():
    with pytest.raises(ProtocolError):
        parse_passthrough(bytes.fromhex("150005aabb"))
    with pytest.raises(ProtocolError):
        parse_passthrough(b"\x15")


def test_sync_request_carries_the_time():
    # A Sunday: the controller's week runs Monday = 1 to Sunday = 7.
    now = datetime(2026, 11, 8, 19, 50, 45)
    assert sync_request_data(now) == bytes((26, 11, 8, 7, 19, 50, 45))
    assert sync_request_data(datetime(2026, 11, 9, 0, 0, 0))[3] == 1


# ---------------------------------------------------------------------- #
# Saved effects                                                            #
# ---------------------------------------------------------------------- #


def test_effect_name_ends_at_the_first_00_or_ff():
    assert decode_name(b"XMAS\x00garbage") == "XMAS"
    assert decode_name(b"XMAS\xff\xff\xff") == "XMAS"
    assert decode_name(b"A" * 25) == "A" * 25
    assert decode_name(b"caf\xe9\x00") == "café"


def test_effect_name_is_padded_and_cut_to_25_bytes():
    assert encode_name("XMAS") == b"XMAS" + b"\x00" * 21
    assert encode_name("X" * 40) == b"X" * 25
    assert encode_name("snow ☃")[:6] == b"snow ?"


def test_custom_entry_layout():
    raw = build_library_entry(
        effect_id=7,
        name="HA Color",
        category=CATEGORY_CUSTOM,
        mode=0,
        speed=127,
        brightness=200,
        segments=(Segment(1, 0xFF, 0x80, 0x00),),
        segment_size=5,
    )
    assert len(raw) == 182
    assert raw[0] == 7
    assert raw[1:26] == b"HA Color" + b"\x00" * 17
    # category, mode, speed, brightness, pixelLen, reverse
    assert raw[26:32] == bytes((2, 0, 127, 200, 0, 0))
    assert raw[32:37] == bytes((1, 0xFF, 0x80, 0x00, 1))
    # Every unused segment still carries flag 1, as the app writes them.
    assert raw[37:] == bytes((0, 0, 0, 0, 1)) * 29
    assert raw == custom_entry(7, "HA Color", (1, 0xFF, 0x80, 0x00), brightness=200)


def test_custom_entry_on_older_firmware_has_four_byte_segments():
    raw = build_library_entry(
        effect_id=7,
        name="HA Color",
        category=CATEGORY_CUSTOM,
        mode=0,
        speed=127,
        brightness=200,
        segments=(Segment(1, 0xFF, 0x80, 0x00),),
        segment_size=4,
    )
    assert len(raw) == 152
    assert raw[32:36] == bytes((1, 0xFF, 0x80, 0x00))
    assert raw[36:] == bytes(4) * 29


def test_builtin_entry_is_32_bytes():
    raw = build_library_entry(
        effect_id=3,
        name="RAINBOW",
        category=CATEGORY_BUILTIN,
        mode=7,
        speed=100,
        brightness=255,
        pixel_len=10,
        reverse=1,
        segment_size=5,
    )
    assert raw == builtin_entry(3, "RAINBOW", mode=7, reverse=1)
    entry = parse_library_entry(raw, 5)
    assert (entry.effect_id, entry.name, entry.category) == (3, "RAINBOW", 1)
    assert (entry.mode, entry.speed, entry.brightness) == (7, 100, 255)
    assert (entry.pixel_len, entry.reverse, entry.segments) == (10, 1, ())


def test_patching_brightness_changes_that_byte_alone():
    """Whatever the controller keeps in bytes that mean nothing stays put."""
    raw = bytearray(custom_entry(4, "PORCH", (3, 1, 2, 3), pad=0xFF))
    raw[37:42] = bytes((0, 9, 9, 9, 0))  # junk in an unused segment
    entry = parse_library_entry(bytes(raw), 5)

    patched = patch_library_entry(entry, 5, brightness=64)

    assert patched[29] == 64
    assert patched[:29] + patched[30:] == bytes(raw[:29] + raw[30:])


def test_patching_with_what_is_already_there_changes_nothing():
    raw = bytearray(custom_entry(4, "PORCH", (3, 1, 2, 3), pad=0xFF))
    raw[37:42] = bytes((0, 9, 9, 9, 0))
    entry = parse_library_entry(bytes(raw), 5)

    patched = patch_library_entry(
        entry,
        5,
        name="PORCH",
        mode=entry.mode,
        speed=entry.speed,
        brightness=entry.brightness,
        # The same pattern as read back: unused segments zeroed, flags set.
        segments=(Segment(3, 1, 2, 3), *[Segment(0)] * 29),
    )

    assert patched == bytes(raw)


def test_patching_a_new_pattern_rewrites_the_segments():
    entry = parse_library_entry(custom_entry(4, "HA Color", (1, 255, 0, 0)), 5)
    patched = patch_library_entry(entry, 5, segments=(Segment(1, 0, 0, 255),))
    assert patched == custom_entry(4, "HA Color", (1, 0, 0, 255))


def test_patching_a_music_entry_keeps_its_extra_byte():
    entry = parse_library_entry(music_entry(9, "PARTY", mode=17), 5)
    patched = patch_library_entry(entry, 5, brightness=10)
    assert len(patched) == 33
    assert patched[29] == 10
    assert patched[32] == 0x2A


def test_same_pattern_ignores_unused_segments():
    lit = Segment(2, 10, 20, 30)
    assert same_pattern((lit, Segment(0, 9, 9, 9, 0)), (lit,))
    assert same_pattern((lit,), (lit, *[Segment(0)] * 29))
    assert not same_pattern((lit,), (Segment(2, 10, 20, 31),))
    # A segment switched to "no colour" is a different pattern, when asked.
    assert same_pattern((lit,), (Segment(2, 10, 20, 30, 0),))
    assert not same_pattern((lit,), (Segment(2, 10, 20, 30, 0),), flags=True)


def test_an_unused_segment_in_the_middle_is_part_of_the_pattern():
    first, last = Segment(1, 1, 1, 1), Segment(1, 2, 2, 2)
    assert not same_pattern((first, Segment(0), last), (first, last))


# ---------------------------------------------------------------------- #
# Sync reply                                                               #
# ---------------------------------------------------------------------- #

_HEADER = (
    bytes((2, 0, 2))  # timer mode, UCS1903, GRB
    + bytes.fromhex("000100c8" "00010258" "00000000" "00000000")  # 1-200, 1-600
    + bytes.fromhex("1042")  # MCU firmware
    + bytes((8,))  # music sensitivity
)
_DAILY = bytes((1, 5, 2, 16, 30, 23, 0)) + bytes((0, 200, 3, 6, 0, 7, 15))
# The documented entry: id 9, effect 9, Dec 20 to Jan 5, 16:30 to 23:00.
_CALENDAR = bytes.fromhex("09090c1401 05101e1700")


def _sync(library, current, *, header=_HEADER, tail=TAIL):
    return (
        header
        + bytes((len(library),))
        + b"".join(library)
        + bytes((1, 12, 5))  # combined effect: effect 12, every 5 minutes
        + bytes((1,))
        + _CALENDAR
        + _DAILY
        + current
        + tail
    )


def test_sync_reply_decodes_block_by_block():
    library = [
        custom_entry(5, "CANDY CANE", (4, 255, 0, 0), (4, 255, 255, 255)),
        builtin_entry(6, "RAINBOW", mode=7, pixel_len=30, reverse=1),
        music_entry(12, "PARTY", mode=17),
    ]
    current = bytes((2, 0, 127, 180, 0, 0)) + segments((4, 255, 0, 0), (4, 255, 255, 255))

    state = parse_sync(_sync(library, current))

    assert state.switch_state == 2
    assert (state.ic_type, state.channel_order) == (0, 2)
    assert state.ports == ((1, 200), (1, 600), (0, 0), (0, 0))
    assert state.mcu_version == 0x1042
    assert state.segment_size == 5

    assert [e.effect_id for e in state.library] == [5, 6, 12]
    assert [e.name for e in state.library] == ["CANDY CANE", "RAINBOW", "PARTY"]
    assert [e.category for e in state.library] == [2, 1, 3]
    assert [e.raw for e in state.library] == library
    candy = state.library[0]
    assert candy.segments[:2] == (Segment(4, 255, 0, 0), Segment(4, 255, 255, 255))
    assert len(candy.segments) == 30
    assert state.entry(6).pixel_len == 30
    assert state.entry(99) is None

    assert state.combined_effect_ids == (12,)
    assert state.combined_interval == 5

    (event,) = state.calendar
    assert (event.entry_id, event.effect_id) == (9, 9)
    assert (event.start_month, event.start_day) == (12, 20)
    assert (event.end_month, event.end_day) == (1, 5)
    assert (event.on_hour, event.on_minute) == (16, 30)
    assert (event.off_hour, event.off_minute) == (23, 0)

    evening, morning = state.daily
    assert (evening.enabled, evening.effect_id, evening.repeat) == (True, 5, 2)
    assert (evening.on_hour, evening.on_minute) == (16, 30)
    assert (evening.off_hour, evening.off_minute) == (23, 0)
    assert (morning.enabled, morning.effect_id, morning.repeat) == (False, 200, 3)

    assert state.current.category == 2
    assert state.current.brightness == 180
    assert same_pattern(state.current.segments, candy.segments)


def test_sync_reply_with_a_builtin_effect_running():
    current = bytes((1, 7, 100, 255, 30, 1))
    state = parse_sync(_sync([builtin_entry(6, "RAINBOW", mode=7)], current))
    assert state.current == CurrentEffect(1, 7, 100, 255, 30, 1)


def test_sync_reply_while_music_plays_carries_two_bytes_of_current_effect():
    state = parse_sync(_sync([music_entry(12, "PARTY", mode=17)], bytes((3, 17))))
    assert state.current == CurrentEffect(3, 17)


def test_sync_reply_from_older_firmware_with_four_byte_segments():
    header = _HEADER[:19] + bytes.fromhex("0012") + _HEADER[21:]  # MCU version 18
    library = [custom_entry(5, "CANDY CANE", (4, 255, 0, 0), size=4)]
    current = bytes((2, 0, 127, 180, 0, 0)) + segments((4, 255, 0, 0), size=4)

    state = parse_sync(_sync(library, current, header=header))

    assert state.segment_size == 4
    assert len(state.library[0].raw) == 152
    assert state.library[0].segments[0] == Segment(4, 255, 0, 0)
    assert state.current.segments[0] == Segment(4, 255, 0, 0)


def test_segment_size_is_read_from_the_reply_when_the_version_misleads():
    """The version rule is ambiguous, so the reply's own shape has the say.

    Here the version says five-byte segments while the data has four, with a
    custom pattern running and none saved, so only the reply's length tells.
    """
    library = [builtin_entry(6, "RAINBOW", mode=7)]
    current = bytes((2, 0, 127, 180, 0, 0)) + segments((4, 255, 0, 0), size=4)

    state = parse_sync(_sync(library, current))

    assert state.mcu_version == 0x1042
    assert state.segment_size == 4
    assert state.current.segments[0] == Segment(4, 255, 0, 0)


def test_segment_size_is_settled_by_where_the_reply_ends():
    """Both sizes can decode a reply; only the right one lands on its end.

    The version here says four-byte segments while the data has five, and
    with no custom pattern saved the shorter reading does not run out of
    bytes. It leaves 30 of them over, which is what gives it away.
    """
    header = _HEADER[:19] + bytes.fromhex("0012") + _HEADER[21:]  # MCU version 18
    library = [builtin_entry(6, "RAINBOW", mode=7)]
    current = bytes((2, 0, 127, 180, 0, 0)) + segments((4, 255, 0, 0), (2, 0, 0, 255))

    state = parse_sync(_sync(library, current, header=header))

    assert state.mcu_version == 18
    assert state.segment_size == 5
    assert state.current.segments[:2] == (Segment(4, 255, 0, 0), Segment(2, 0, 0, 255))
    assert all(segment.count == 0 for segment in state.current.segments[2:])


def test_sync_reply_that_stops_after_the_library():
    """Older firmware is said to end its reply early; what is missing is None."""
    data = _HEADER + bytes((1,)) + builtin_entry(6, "RAINBOW", mode=7)
    state = parse_sync(data)
    assert len(state.library) == 1
    assert state.combined_effect_ids is None
    assert state.calendar is None
    assert state.daily is None
    assert state.current is None


def test_sync_reply_with_no_saved_effects():
    state = parse_sync(_sync([], bytes((1, 181, 100, 255, 30, 1))))
    assert state.library == ()
    assert state.current.mode == 181  # a solid colour preview


@pytest.mark.parametrize(
    "data",
    [
        b"",
        _HEADER[:10],
        # Says three saved effects, carries one.
        _HEADER + bytes((3,)) + builtin_entry(6, "RAINBOW", mode=7),
        # A category no effect has.
        _HEADER + bytes((1,)) + builtin_entry(6, "RAINBOW", mode=7)[:26] + bytes(6),
        # A switch state that does not exist.
        bytes((9,)) + _HEADER[1:] + bytes((0,)),
    ],
)
def test_sync_reply_that_does_not_fit_is_refused(data):
    with pytest.raises(ProtocolError):
        parse_sync(data)


def test_two_saved_effects_with_one_id_are_refused():
    library = [builtin_entry(6, "A", mode=1), builtin_entry(6, "B", mode=2)]
    with pytest.raises(ProtocolError):
        parse_sync(_sync(library, bytes((1, 1, 100, 255, 10, 0))))


# ---------------------------------------------------------------------- #
# Telling what is showing                                                  #
# ---------------------------------------------------------------------- #


def test_shows_entry_compares_a_custom_pattern_by_content():
    entry = parse_library_entry(custom_entry(5, "X", (4, 255, 0, 0), brightness=180), 5)
    running = CurrentEffect(2, 0, 127, 180, 0, 0, (Segment(4, 255, 0, 0),))
    assert shows_entry(running, entry)
    assert not shows_entry(None, entry)
    # The same pattern at another brightness is the effect before a re-save.
    assert not shows_entry(CurrentEffect(2, 0, 127, 90, 0, 0, running.segments), entry)
    assert not shows_entry(
        CurrentEffect(2, 0, 127, 180, 0, 0, (Segment(4, 0, 255, 0),)), entry
    )
    # What the current-effect record keeps in pixelLen and reverse for a
    # custom pattern is left over from an earlier effect.
    assert shows_entry(CurrentEffect(2, 0, 127, 180, 30, 1, running.segments), entry)


def test_shows_entry_compares_a_builtin_effect_by_its_settings():
    entry = parse_library_entry(builtin_entry(6, "RAINBOW", mode=7, pixel_len=30), 5)
    assert shows_entry(CurrentEffect(1, 7, 100, 255, 30, 0), entry)
    assert not shows_entry(CurrentEffect(1, 8, 100, 255, 30, 0), entry)
    assert not shows_entry(CurrentEffect(1, 7, 100, 255, 31, 0), entry)
    # A solid colour preview is recorded as built-in mode 181.
    assert not shows_entry(CurrentEffect(1, 181, 100, 255, 30, 0), entry)


def test_shows_entry_compares_a_music_effect_by_its_number():
    entry = parse_library_entry(music_entry(12, "PARTY", mode=17), 5)
    assert shows_entry(CurrentEffect(3, 17), entry)
    assert not shows_entry(CurrentEffect(3, 4), entry)


# ---------------------------------------------------------------------- #
# New effect ids                                                           #
# ---------------------------------------------------------------------- #


def _state_with_ids(*ids):
    library = [builtin_entry(effect_id, "E", mode=1) for effect_id in ids]
    return parse_sync(_sync(library, bytes((1, 1, 100, 255, 10, 0))))


def test_new_effect_takes_the_smallest_unused_id():
    assert unused_effect_id(_state_with_ids()) == 1
    assert unused_effect_id(_state_with_ids(1, 2, 4)) == 3
    assert unused_effect_id(_state_with_ids(1, 2, 3)) == 4


def test_new_effect_id_stays_clear_of_the_combined_effect_id():
    """Id 200 stands for the combined effect; a new id never gets near it."""
    assert unused_effect_id(_state_with_ids(*range(1, 60))) == 60
    assert unused_effect_id(_state_with_ids(*range(141, 200))) == 1
    # Fifty-nine effects with high ids still leave a low one free.
    assert unused_effect_id(_state_with_ids(*range(2, 60), 250)) == 1


def test_no_id_is_offered_once_the_library_is_full():
    assert unused_effect_id(_state_with_ids(*range(1, 61))) is None


# ---------------------------------------------------------------------- #
# Discovery                                                                #
# ---------------------------------------------------------------------- #


def test_discovery_request_bytes():
    assert DISCOVERY_REQUEST == bytes.fromhex("53505445434806000000")


def _discovery_reply(code=b"TL12345678", name=b"Front House", extra=b""):
    body = bytes((1, 0, len(code))) + code + bytes((len(name),)) + name + extra
    return b"SPTECH\x06" + len(body).to_bytes(3, "big") + body


def test_discovery_reply_gives_the_code_and_name():
    reply = parse_discovery_reply(_discovery_reply())
    assert (reply.device_code, reply.name) == ("TL12345678", "Front House")


def test_discovery_reply_may_carry_a_hash_key_after_the_name():
    reply = parse_discovery_reply(_discovery_reply(extra=b"\x04abcd"))
    assert (reply.device_code, reply.name) == ("TL12345678", "Front House")


def test_discovery_reply_name_is_utf8():
    reply = parse_discovery_reply(_discovery_reply(name="Café".encode()))
    assert reply.name == "Café"


@pytest.mark.parametrize(
    "datagram",
    [
        b"",
        b"hello",
        DISCOVERY_REQUEST,  # our own request, heard back from a broadcast
        _discovery_reply()[:-3],  # length no longer matches the datagram
        b"SPTECH\x0b\x00\x00\x01\x00",  # a heartbeat reply
        _discovery_reply(code=b""),
    ],
)
def test_other_datagrams_are_not_discovery_replies(datagram):
    assert parse_discovery_reply(datagram) is None
