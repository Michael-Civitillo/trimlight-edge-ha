"""Tests for what the pattern actions take, and what they send.

``trimlight_edge.show_pattern`` first, which the others are built on: a pattern to
save is described by the same fields and a name, and a saved effect is
described back in them.
"""

import json
from pathlib import Path

import pytest
import voluptuous as vol
import yaml
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv

from custom_components.trimlight_edge.const import (
    EFFECT_CATEGORY_BUILTIN,
    EFFECT_CATEGORY_CUSTOM,
    PATTERN_DEFAULT_PIXEL_LEN,
    PATTERN_DEFAULT_SPEED,
    PATTERN_MAX_BUILTIN_MODE,
    PATTERN_MAX_COLORS,
    PATTERN_MAX_COUNT,
    PATTERN_MAX_CUSTOM_MODE,
    PATTERN_MAX_PIXEL_LEN,
    PATTERN_MAX_SAVED,
    PATTERN_NAME_MAX_LENGTH,
    SERVICE_CREATE_BACKUP,
    SERVICE_DELETE_PATTERN,
    SERVICE_GET_BACKUP,
    SERVICE_GET_PATTERNS,
    SERVICE_RESTORE_BACKUP,
    SERVICE_SAVE_PATTERN,
    SERVICE_SET_OVERLAYS,
    SERVICE_SHOW_PATTERN,
)
from custom_components.trimlight_edge.pattern import (
    DELETE_PATTERN_SCHEMA,
    SAVE_PATTERN_SCHEMA,
    SET_OVERLAYS_SCHEMA,
    SHOW_PATTERN_SCHEMA,
    as_saved,
    build_pattern,
    describe_effect,
    name_key,
    pattern_name,
)

_INTEGRATION = Path(__file__).parent.parent / "custom_components" / "trimlight_edge"

# The schemas the way Home Assistant applies them to a call of each action.
_SCHEMA = cv.make_entity_service_schema(SHOW_PATTERN_SCHEMA)
_SAVE_SCHEMA = cv.make_entity_service_schema(SAVE_PATTERN_SCHEMA)
_DELETE_SCHEMA = cv.make_entity_service_schema(DELETE_PATTERN_SCHEMA)
_OVERLAYS_SCHEMA = cv.make_entity_service_schema(SET_OVERLAYS_SCHEMA)

# Each action, and the fields its schema takes.
_ACTIONS = {
    SERVICE_SHOW_PATTERN: SHOW_PATTERN_SCHEMA,
    SERVICE_SAVE_PATTERN: SAVE_PATTERN_SCHEMA,
    SERVICE_DELETE_PATTERN: DELETE_PATTERN_SCHEMA,
    SERVICE_GET_PATTERNS: {},
    SERVICE_SET_OVERLAYS: SET_OVERLAYS_SCHEMA,
    SERVICE_CREATE_BACKUP: {},
    SERVICE_RESTORE_BACKUP: {},
    SERVICE_GET_BACKUP: {},
}


def _fields(**data):
    """Return the action's fields as Home Assistant hands them to the light."""
    checked = _SCHEMA({"entity_id": "light.front_house", **data})
    del checked["entity_id"]
    return checked


def _pattern(current_brightness=255, **data):
    """Return what goes to the controller for a call with these fields."""
    return build_pattern(_fields(**data), current_brightness)


def _entry(index, count, color):
    return {"index": index, "count": count, "color": color, "disable": False}


# --------------------------------------------------------------------------- #
# The two calls the feature request gave as examples                          #
# --------------------------------------------------------------------------- #


def test_pattern_of_your_own_is_sent_as_a_custom_effect():
    """Colours and bulbs per colour, as API docs section 11 takes them."""
    assert _pattern(
        colors=["#FF0000", "#FFFFFF"],
        counts=[4, 4],
        mode=1,
        speed=60,
        brightness=200,
    ) == {
        "category": 1,
        "mode": 1,
        "speed": 60,
        "brightness": 200,
        "pixels": [_entry(0, 4, 0xFF0000), _entry(1, 4, 0xFFFFFF)],
    }


def test_built_in_animation_is_sent_as_a_built_in_effect():
    """An animation by its number, as API docs section 10 takes it."""
    assert _pattern(
        builtin=42, pixel_len=10, reverse=False, speed=100, brightness=200
    ) == {
        "category": 0,
        "mode": 42,
        "speed": 100,
        "brightness": 200,
        "pixelLen": 10,
        "reverse": False,
    }


# --------------------------------------------------------------------------- #
# Colours                                                                     #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("given", "sent"),
    [
        ("#FF0000", 0xFF0000),
        ("#00ff7f", 0x00FF7F),
        ("0000FF", 0x0000FF),
        ("  #FFC800 ", 0xFFC800),
        ([255, 0, 0], 0xFF0000),
        ([0, 128, 255], 0x0080FF),
        ((221, 100, 20), 0xDD6414),
        # A template renders its numbers as text.
        (["255", "255", "255"], 0xFFFFFF),
        ([0, 0, 0], 0x000000),
    ],
)
def test_colour_is_read_from_hex_or_from_red_green_and_blue(given, sent):
    assert _pattern(colors=[given])["pixels"] == [_entry(0, 1, sent)]


@pytest.mark.parametrize(
    "given",
    [
        # Hex digits left unquoted in YAML arrive as a number, and would
        # quietly turn into some other colour.
        112233,
        0xFF0000,
        "red",
        "#FFF",
        "#FF00000",
        "#GG0000",
        "0xFF0000",
        "",
        [255, 0],
        [255, 0, 0, 0],
        [256, 0, 0],
        [-1, 0, 0],
        ["x", 0, 0],
        None,
        True,
        1.5,
        {"red": 255},
    ],
)
def test_anything_else_is_refused_as_a_colour(given):
    with pytest.raises(vol.Invalid):
        _fields(colors=[given])


def test_refusal_of_a_colour_says_how_one_is_written():
    """The message is what an automation's trace, or the UI, shows."""
    with pytest.raises(vol.Invalid, match='"#RRGGBB" \\(in quotes\\)'):
        _fields(colors=[112233])
    with pytest.raises(vol.Invalid, match="'crimson' is not a colour"):
        _fields(colors=["crimson"])


def test_one_colour_need_not_be_in_a_list():
    assert _pattern(colors="#00FF00")["pixels"] == [_entry(0, 1, 0x00FF00)]


def test_red_green_and_blue_on_their_own_are_not_taken_for_one_colour():
    """``colors: [255, 0, 0]`` could as well be three colours, so it is refused."""
    with pytest.raises(vol.Invalid):
        _fields(colors=[255, 0, 0])


def test_only_the_colours_in_use_are_sent():
    """A short list, in order, and never more than the controller's 30 entries."""
    colours = [[index, 0, 255 - index] for index in range(PATTERN_MAX_COLORS)]
    pixels = _pattern(colors=colours, counts=[2] * PATTERN_MAX_COLORS)["pixels"]

    assert [entry["index"] for entry in pixels] == list(range(30))
    assert pixels[0] == _entry(0, 2, 0x0000FF)
    assert pixels[29] == _entry(29, 2, 0x1D00E2)

    with pytest.raises(vol.Invalid):
        _fields(colors=[*colours, "#FFFFFF"])
    with pytest.raises(vol.Invalid):
        _fields(colors=[])


# --------------------------------------------------------------------------- #
# Sections the pattern passes by                                              #
# --------------------------------------------------------------------------- #


def test_skip_in_a_colours_place_leaves_those_bulbs_off():
    """The dot with the "X" in the Trimlight app, which its guide calls zoning.

    Trimlight's own example: 26 bulbs red, 22 green, 18 left off, 25 blue.
    The entry is sent with the API's ``disable`` flag and no colour.
    """
    pixels = _pattern(
        colors=["#FF0000", "#00FF00", "skip", "#0000FF"], counts=[26, 22, 18, 25]
    )["pixels"]

    assert pixels == [
        _entry(0, 26, 0xFF0000),
        _entry(1, 22, 0x00FF00),
        {"index": 2, "count": 18, "color": 0, "disable": True},
        _entry(3, 25, 0x0000FF),
    ]


@pytest.mark.parametrize("given", ["skip", "SKIP", " Skip "])
def test_skip_is_read_however_it_is_cased(given):
    pixels = _pattern(colors=["#FF0000", given])["pixels"]
    assert pixels[1] == {"index": 1, "count": 1, "color": 0, "disable": True}


def test_black_is_a_colour_and_not_a_section_passed_by():
    """Black bulbs are part of the pattern, and move with it. Skipped ones do not."""
    pixels = _pattern(colors=["#FF0000", "#000000"])["pixels"]
    assert pixels[1] == _entry(1, 1, 0x000000)


@pytest.mark.parametrize("colors", [["skip"], ["skip", "SKIP"], "skip"])
def test_pattern_of_nothing_but_skipped_sections_is_refused(colors):
    """It would leave the strip dark on a light Home Assistant shows as on."""
    with pytest.raises(ServiceValidationError) as raised:
        _pattern(colors=colors)
    assert str(raised.value) == (
        "'colors' needs at least one colour next to the sections to 'skip'"
    )


# --------------------------------------------------------------------------- #
# Bulbs per colour                                                            #
# --------------------------------------------------------------------------- #


def test_every_colour_gets_one_bulb_when_no_counts_are_given():
    pixels = _pattern(colors=["#FF0000", "#00FF00", "#0000FF"])["pixels"]
    assert [entry["count"] for entry in pixels] == [1, 1, 1]


def test_counts_go_with_the_colours_in_order():
    pixels = _pattern(colors=["#FF0000", "#FFFFFF"], counts=[1, 60])["pixels"]
    assert pixels == [_entry(0, 1, 0xFF0000), _entry(1, 60, 0xFFFFFF)]


@pytest.mark.parametrize("counts", [[4], [4, 4, 4], []])
def test_counts_that_do_not_match_the_colours_are_refused(counts):
    """Padding or dropping a count would be a guess at the pattern meant."""
    with pytest.raises(ServiceValidationError, match="one count for each colour"):
        _pattern(colors=["#FF0000", "#FFFFFF"], counts=counts)


def test_refusal_of_mismatched_counts_says_how_many_of_each():
    with pytest.raises(ServiceValidationError) as raised:
        _pattern(colors=["#FF0000", "#FFFFFF"], counts=[4, 4, 4])
    assert str(raised.value) == (
        "Give one count for each colour: 'colors' lists 2, 'counts' lists 3"
    )


@pytest.mark.parametrize("count", [0, -1, PATTERN_MAX_COUNT + 1, "many", None])
def test_count_outside_what_the_controller_takes_is_refused(count):
    with pytest.raises(vol.Invalid):
        _fields(colors=["#FF0000"], counts=[count])


# --------------------------------------------------------------------------- #
# One kind of pattern per call                                                #
# --------------------------------------------------------------------------- #


def test_call_that_names_no_pattern_is_refused():
    with pytest.raises(ServiceValidationError) as raised:
        _pattern(speed=100, brightness=200)
    assert str(raised.value) == (
        "Give either 'colors', for a pattern of your own, or 'builtin', for"
        " one of the built-in animations"
    )


def test_call_that_names_both_kinds_is_refused():
    with pytest.raises(ServiceValidationError, match=r"not both$"):
        _pattern(colors=["#FF0000"], builtin=42)


@pytest.mark.parametrize(
    ("misplaced", "named"),
    [
        ({"counts": [4]}, "'counts'"),
        ({"mode": 1}, "'mode'"),
        ({"counts": [4], "mode": 1}, "'counts' and 'mode'"),
    ],
)
def test_fields_of_a_pattern_of_your_own_are_refused_with_a_built_in(
    misplaced, named
):
    """A ``mode`` next to ``builtin`` reads like the animation to play."""
    with pytest.raises(ServiceValidationError) as raised:
        _pattern(builtin=42, **misplaced)
    assert str(raised.value) == (
        f"{named} cannot be used with 'builtin': a built-in animation takes"
        " 'pixel_len' and 'reverse'"
    )


@pytest.mark.parametrize(
    ("misplaced", "named"),
    [
        ({"pixel_len": 10}, "'pixel_len'"),
        ({"reverse": False}, "'reverse'"),
        ({"pixel_len": 10, "reverse": True}, "'pixel_len' and 'reverse'"),
    ],
)
def test_fields_of_a_built_in_are_refused_with_a_pattern_of_your_own(
    misplaced, named
):
    with pytest.raises(ServiceValidationError) as raised:
        _pattern(colors=["#FF0000"], **misplaced)
    assert str(raised.value) == (
        f"{named} cannot be used with 'colors': a pattern of your own takes"
        " 'counts' and 'mode'"
    )


def test_field_the_action_does_not_have_is_refused():
    """A misspelt field fails the call. It is not quietly left out."""
    # Newer voluptuous suggests the field that was meant.
    refused = "extra keys not allowed|not a valid option"
    with pytest.raises(vol.Invalid, match=refused):
        _fields(colours=["#FF0000"])
    with pytest.raises(vol.Invalid, match=refused):
        _fields(builtin=42, effect="NEW YEAR")


# --------------------------------------------------------------------------- #
# What is left out, and the ranges                                            #
# --------------------------------------------------------------------------- #


def test_pattern_of_your_own_stands_still_at_medium_speed_by_default():
    pattern = _pattern(colors=["#FF0000"])
    assert (pattern["mode"], pattern["speed"]) == (0, PATTERN_DEFAULT_SPEED)


def test_built_in_animation_runs_forward_by_default():
    pattern = _pattern(builtin=0)
    assert pattern == {
        "category": 0,
        "mode": 0,
        "speed": PATTERN_DEFAULT_SPEED,
        "brightness": 255,
        "pixelLen": PATTERN_DEFAULT_PIXEL_LEN,
        "reverse": False,
    }


@pytest.mark.parametrize("kind", [{"colors": ["#FF0000"]}, {"builtin": 42}])
def test_pattern_keeps_the_brightness_the_light_has(kind):
    """Like a colour, a pattern named no brightness leaves it as it is."""
    assert _pattern(current_brightness=171, **kind)["brightness"] == 171
    assert _pattern(current_brightness=171, brightness=40, **kind)["brightness"] == 40


@pytest.mark.parametrize("kind", [{"colors": ["#FF0000"]}, {"builtin": 42}])
def test_light_dimmed_to_nothing_shows_its_pattern_at_full_brightness(kind):
    """A pattern at brightness 0 could not be seen at all."""
    assert _pattern(current_brightness=0, **kind)["brightness"] == 255


@pytest.mark.parametrize(
    ("kind", "field", "lowest", "highest"),
    [
        ({"colors": ["#FF0000"]}, "mode", 0, PATTERN_MAX_CUSTOM_MODE),
        ({"colors": ["#FF0000"]}, "speed", 0, 255),
        ({"colors": ["#FF0000"]}, "brightness", 1, 255),
        ({}, "builtin", 0, PATTERN_MAX_BUILTIN_MODE),
        ({"builtin": 42}, "pixel_len", 1, PATTERN_MAX_PIXEL_LEN),
        ({"builtin": 42}, "speed", 0, 255),
        ({"builtin": 42}, "brightness", 1, 255),
    ],
)
def test_number_is_taken_within_the_range_the_api_documents(
    kind, field, lowest, highest
):
    sent_as = {"builtin": "mode", "pixel_len": "pixelLen"}.get(field, field)
    for value in (lowest, highest):
        assert _pattern(**kind, **{field: value})[sent_as] == value
    for value in (lowest - 1, highest + 1, "fast", None):
        with pytest.raises(vol.Invalid):
            _fields(**kind, **{field: value})


def test_documented_ranges_are_the_ones_in_the_api_docs():
    """API docs sections 10 and 11: effect fields, and pixel fields."""
    assert PATTERN_MAX_COLORS == 30  # Pixel index range [0, 29].
    assert PATTERN_MAX_COUNT == 60  # Pixel count range [0, 60].
    assert PATTERN_MAX_CUSTOM_MODE == 16  # Custom effect modes [0, 16].
    assert PATTERN_MAX_BUILTIN_MODE == 179  # Built-in effect modes [0, 179].
    assert PATTERN_MAX_PIXEL_LEN == 90  # Pixel length range [1, 90].


def test_numbers_are_sent_as_whole_numbers_however_they_arrive():
    """The UI hands over a mode as text and a slider's value as a float."""
    pattern = _pattern(
        colors=["#FF0000"], counts=["4"], mode="3", speed=60.0, brightness="200"
    )
    assert pattern["mode"] == 3
    assert pattern["speed"] == 60
    assert pattern["brightness"] == 200
    assert pattern["pixels"] == [_entry(0, 4, 0xFF0000)]
    # What goes out is plain JSON, with no float where a whole number belongs.
    assert json.dumps(pattern) == json.dumps(
        {
            "category": 1,
            "mode": 3,
            "speed": 60,
            "brightness": 200,
            "pixels": [_entry(0, 4, 0xFF0000)],
        }
    )

    built_in = _pattern(builtin="42", pixel_len=30.0, reverse="true")
    assert (built_in["mode"], built_in["pixelLen"], built_in["reverse"]) == (
        42,
        30,
        True,
    )


# --------------------------------------------------------------------------- #
# The name a pattern is saved under                                           #
# --------------------------------------------------------------------------- #


def _name(value):
    """Return a name as a pattern new to the controller is saved under."""
    return pattern_name(value)


@pytest.mark.parametrize(
    ("given", "saved_as"),
    [
        ("Game Day", "Game Day"),
        ("CARS", "CARS"),
        ("4th of July", "4th of July"),
        ("Valentine's Day", "Valentine's Day"),
        # The longest name there is: the one the limit was taken from.
        ("INDEPENDENCE DAY", "INDEPENDENCE DAY"),
        # A space nobody can see is one of the things error 12006 was traced to.
        ("  Game Day ", "Game Day"),
        ("Game   Day", "Game Day"),
        ("Game\tDay\n", "Game Day"),
        # What a phone's keyboard types for an apostrophe.
        ("Valentine\u2019s Day", "Valentine's Day"),
        ("Valentine\u2018s Day", "Valentine's Day"),
        ("Valentine`s Day", "Valentine's Day"),
        ("Valentine\u00b4s Day", "Valentine's Day"),
        ("Valentine\u02bcs Day", "Valentine's Day"),
        ("7", "7"),
    ],
)
def test_name_is_tidied_up_and_kept_as_it_was_written(given, saved_as):
    assert _name(given) == saved_as


@pytest.mark.parametrize(
    ("given", "problem"),
    [
        ("", "needs a name"),
        ("   ", "needs a name"),
        ("A" * (PATTERN_NAME_MAX_LENGTH + 1), "is 17 characters long"),
        ("Fire & Ice", "letters, digits, spaces and apostrophes only"),
        ("No\u00ebl", "letters, digits, spaces and apostrophes only"),
        ("Go Team!", "letters, digits, spaces and apostrophes only"),
        ("Red/Green", "letters, digits, spaces and apostrophes only"),
        ("Party \U0001f389", "letters, digits, spaces and apostrophes only"),
        ('Say "hi"', "letters, digits, spaces and apostrophes only"),
        ("Half-time", "letters, digits, spaces and apostrophes only"),
        ("under_score", "letters, digits, spaces and apostrophes only"),
    ],
)
def test_name_that_could_trouble_a_controller_is_refused(given, problem):
    """Odd characters in an effect's name are among the causes of error 12006."""
    with pytest.raises(vol.Invalid, match=problem):
        _name(given)


@pytest.mark.parametrize("given", [None, ["Game Day"], {"name": "Game Day"}])
def test_name_has_to_be_text(given):
    with pytest.raises(vol.Invalid):
        _name(given)
    with pytest.raises(vol.Invalid):
        _SAVE_SCHEMA(
            {"entity_id": "light.front_house", "name": given, "colors": ["#FF0000"]}
        )


def test_name_of_a_pattern_to_save_reaches_the_light_as_written():
    """The light checks it: it knows the names the controller already has."""
    checked = _SAVE_SCHEMA(
        {
            "entity_id": "light.front_house",
            "name": " ST. PATRICK'S DAY ",
            "colors": ["#00FF00"],
        }
    )
    assert checked["name"] == " ST. PATRICK'S DAY "


def test_pattern_to_save_has_to_have_a_name():
    with pytest.raises(vol.Invalid, match="required key not provided"):
        _SAVE_SCHEMA({"entity_id": "light.front_house", "colors": ["#FF0000"]})


def test_name_limit_is_the_longest_name_a_controller_was_seen_to_keep():
    """Raising it is a decision to make with a controller at hand: see const.py."""
    assert len("INDEPENDENCE DAY") == PATTERN_NAME_MAX_LENGTH
    assert _name("A" * PATTERN_NAME_MAX_LENGTH) == "A" * PATTERN_NAME_MAX_LENGTH


@pytest.mark.parametrize(
    "other", ["GAME DAY", "game day", " Game  Day ", "gAME dAY"]
)
def test_names_that_differ_in_case_or_spacing_are_one_name(other):
    """The Trimlight app lists names in capitals, where these look the same."""
    assert name_key(other) == name_key("Game Day")
    assert name_key("Game Day 2") != name_key("Game Day")


@pytest.mark.parametrize("apostrophe", ["\u2019", "\u2018", "`", "\u00b4", "\u02bc"])
def test_names_that_differ_in_their_apostrophe_are_one_name(apostrophe):
    """A phone's keyboard puts in a curved one, and the two look the same."""
    assert name_key(f"VALENTINE{apostrophe}S DAY") == name_key("Valentine's Day")


def test_pattern_to_save_takes_what_a_pattern_to_show_takes():
    """One description of a pattern, for both actions."""
    fields = {
        "colors": ["#FF0000", "skip"], "counts": [4, 2], "mode": 3,
        "speed": 60, "brightness": 200,
    }
    saved = _SAVE_SCHEMA(
        {"entity_id": "light.front_house", "name": "Game Day", **fields}
    )
    del saved["entity_id"], saved["name"]
    assert saved == _fields(**fields)


def test_name_of_an_effect_to_delete_is_taken_as_written():
    """It has to match an effect the controller has, however that was named."""
    checked = _DELETE_SCHEMA(
        {"entity_id": "light.front_house", "name": " Fire & Ice! "}
    )
    assert checked["name"] == " Fire & Ice! "
    with pytest.raises(vol.Invalid):
        _DELETE_SCHEMA({"entity_id": "light.front_house"})
    with pytest.raises(
        vol.Invalid, match=r"extra keys not allowed|not a valid option"
    ):
        _DELETE_SCHEMA(
            {"entity_id": "light.front_house", "name": "CARS", "force": True}
        )


def test_controller_keeps_as_many_effects_as_the_api_docs_say():
    """API docs section 12: "Up to 60 effects can be saved"."""
    assert PATTERN_MAX_SAVED == 60


# --------------------------------------------------------------------------- #
# A pattern as it is saved, and a saved effect as it is described             #
# --------------------------------------------------------------------------- #


def test_pattern_of_your_own_is_saved_with_all_thirty_entries():
    """The shape a controller reports effects in: the unused entries empty."""
    pattern = _pattern(colors=["#FF0000", "skip"], counts=[4, 2])
    saved = as_saved(pattern)

    assert [entry["index"] for entry in saved["pixels"]] == list(range(30))
    assert saved["pixels"][:2] == pattern["pixels"]
    assert all(
        entry == {"index": entry["index"], "count": 0, "color": 0, "disable": False}
        for entry in saved["pixels"][2:]
    )
    assert {key: saved[key] for key in saved if key != "pixels"} == {
        key: pattern[key] for key in pattern if key != "pixels"
    }
    # The pattern it was made from is left as it was.
    assert len(pattern["pixels"]) == 2


def test_pattern_that_fills_every_entry_is_saved_as_it_is():
    pattern = _pattern(colors=["#FF0000"] * PATTERN_MAX_COLORS)
    assert as_saved(pattern) == pattern


def test_built_in_animation_is_saved_as_it_is_shown():
    pattern = _pattern(builtin=42, pixel_len=30, reverse=True)
    saved = as_saved(pattern)
    assert saved == pattern
    assert saved is not pattern
    assert "pixels" not in saved


@pytest.mark.parametrize(
    "fields",
    [
        {"colors": ["#FF0000"], "counts": [1], "mode": 0, "speed": 127,
         "brightness": 255},
        {"colors": ["#FF0000", "#FFFFFF"], "counts": [4, 4], "mode": 1,
         "speed": 60, "brightness": 200},
        {"colors": ["#FF0000", "#00FF00", "skip", "#0000FF"],
         "counts": [26, 22, 18, 25], "mode": 11, "speed": 0, "brightness": 1},
        {"colors": ["#000000", "#00FF7F"], "counts": [60, 1], "mode": 16,
         "speed": 255, "brightness": 128},
        {"colors": [f"#{index:02X}00FF" for index in range(PATTERN_MAX_COLORS)],
         "counts": [index + 1 for index in range(PATTERN_MAX_COLORS)],
         "mode": 7, "speed": 12, "brightness": 99},
        {"builtin": 42, "pixel_len": 10, "reverse": False, "speed": 100,
         "brightness": 200},
        {"builtin": 0, "pixel_len": 1, "reverse": True, "speed": 0,
         "brightness": 255},
        {"builtin": 179, "pixel_len": 90, "reverse": False, "speed": 255,
         "brightness": 1},
    ],
)
def test_saved_effect_is_described_in_the_fields_it_was_saved_from(fields):
    """What ``get_patterns`` answers can be handed straight back to ``save_pattern``.

    The designer card depends on it: it shows an effect from this description
    and saves it again from the same fields.
    """
    pattern = _pattern(**fields)
    effect = {"id": 7, "name": "Game Day", **as_saved(pattern)}

    described = describe_effect(effect, pattern["category"])

    assert described == {"name": "Game Day", **fields}
    # And back: the description makes the pattern it was taken from.
    assert _pattern(**{k: v for k, v in described.items() if k != "name"}) == pattern
    assert _name(described["name"]) == "Game Day"


def test_effect_is_described_in_the_order_the_controller_plays_it():
    """By index, with the entries that light nothing left out."""
    effect = {
        "id": 3, "name": "MIXED", "mode": 2, "speed": 50, "brightness": 80,
        "pixels": [
            {"index": 2, "count": 3, "color": 0x0000FF, "disable": False},
            {"index": 0, "count": 1, "color": 0xFF0000, "disable": False},
            {"index": 1, "count": 0, "color": 0x00FF00, "disable": False},
            {"index": 3, "count": 0, "color": 0, "disable": True},
        ],
    }
    assert describe_effect(effect, EFFECT_CATEGORY_CUSTOM) == {
        "name": "MIXED",
        "colors": ["#FF0000", "#0000FF"],
        "counts": [1, 3],
        "mode": 2,
        "speed": 50,
        "brightness": 80,
    }


def test_effect_made_in_the_trimlight_app_is_described_as_it_is_stored():
    """Even where it holds more than ``save_pattern`` takes.

    Trimlight's guide gives an entry up to 90 bulbs, and the API 60. The
    count is passed on as stored, so the designer can show the effect and
    say what it cannot save; nothing is cut down behind the user's back.
    """
    effect = {
        "id": 3, "name": "LONG", "mode": 0, "speed": 0, "brightness": 255,
        "pixels": [{"index": 0, "count": 90, "color": 0xFFFFFF, "disable": False}],
    }
    assert describe_effect(effect, EFFECT_CATEGORY_CUSTOM)["counts"] == [90]


@pytest.mark.parametrize(
    ("effect", "category", "described"),
    [
        # Whatever is not a number in the field's range is left out.
        (
            {"name": "ODD", "mode": 99, "speed": "fast", "brightness": 256,
             "pixels": "none"},
            EFFECT_CATEGORY_CUSTOM,
            {"name": "ODD", "colors": [], "counts": []},
        ),
        (
            {"name": "ODD", "mode": True, "speed": -1, "brightness": None,
             "pixels": [
                 None,
                 "red",
                 {"index": 0, "count": True, "color": 0xFF0000},
                 {"index": 1, "count": 2, "color": 0x1000000},
                 {"index": 2, "count": 2, "color": "red"},
                 {"index": 3, "count": 2.5, "color": 0x00FF00},
                 {"index": 4, "count": 2, "color": 0x0000FF},
                 {"index": 5, "count": 3, "disable": True},
             ]},
            EFFECT_CATEGORY_CUSTOM,
            {"name": "ODD", "colors": ["#0000FF", "skip"], "counts": [2, 3]},
        ),
        # Entries that cannot be put in order stay in the order they came.
        (
            {"name": "ODD", "mode": 1,
             "pixels": [
                 {"index": "b", "count": 1, "color": 0x0000FF},
                 {"count": 2, "color": 0xFF0000},
             ]},
            EFFECT_CATEGORY_CUSTOM,
            {"name": "ODD", "colors": ["#0000FF", "#FF0000"], "counts": [1, 2],
             "mode": 1},
        ),
        (
            {"name": "ODD", "mode": 180, "pixelLen": 0, "reverse": "no",
             "speed": 5, "brightness": 6},
            EFFECT_CATEGORY_BUILTIN,
            {"name": "ODD", "speed": 5, "brightness": 6},
        ),
        (
            {"name": "ODD", "mode": 5, "pixelLen": 91, "reverse": 1},
            EFFECT_CATEGORY_BUILTIN,
            {"name": "ODD", "builtin": 5},
        ),
        # Neither kind: its name, and what any effect has.
        ({"name": "ODD", "mode": 3, "speed": 5}, None, {"name": "ODD", "speed": 5}),
        ({"name": "ODD", "mode": 3}, 2, {"name": "ODD"}),
    ],
)
def test_effect_a_controller_reports_oddly_is_described_as_far_as_it_goes(
    effect, category, described
):
    """What a controller reports is data from outside, and is never trusted whole."""
    assert describe_effect(effect, category) == described


# --------------------------------------------------------------------------- #
# What the UI is told about the actions                                       #
# --------------------------------------------------------------------------- #


def _schema_fields(schema=SHOW_PATTERN_SCHEMA) -> set[str]:
    return {str(marker) for marker in schema}


def test_services_yaml_describes_the_fields_each_action_takes():
    """Each field shows up in the UI, and none the action would refuse."""
    services = yaml.safe_load((_INTEGRATION / "services.yaml").read_text())

    assert list(services) == list(_ACTIONS)
    for name, schema in _ACTIONS.items():
        action = services[name]
        assert action["target"] == {
            "entity": {"integration": "trimlight_edge", "domain": "light"}
        }
        fields = action.get("fields", {})
        assert set(fields) == _schema_fields(schema)
        # Only a name is required: which of the other fields go together
        # depends on the pattern.
        assert {key for key, field in fields.items() if field.get("required")} == {
            str(marker) for marker in schema if isinstance(marker, vol.Required)
        }


def test_services_yaml_offers_the_ranges_the_action_takes():
    """A value picked in the UI is never one the action then refuses."""
    services = yaml.safe_load((_INTEGRATION / "services.yaml").read_text())
    fields = services[SERVICE_SHOW_PATTERN]["fields"]

    def limits(field):
        number = fields[field]["selector"]["number"]
        return number["min"], number["max"]

    assert limits("builtin") == (0, PATTERN_MAX_BUILTIN_MODE)
    assert limits("pixel_len") == (1, PATTERN_MAX_PIXEL_LEN)
    assert limits("speed") == (0, 255)
    assert limits("brightness") == (1, 255)
    assert fields["mode"]["selector"]["select"]["options"] == [
        str(mode) for mode in range(PATTERN_MAX_CUSTOM_MODE + 1)
    ]
    for field in ("builtin", "pixel_len", "speed", "brightness"):
        low, high = limits(field)
        kind = {} if field == "builtin" else {"builtin": 42}
        _fields(**kind, **{field: low})
        _fields(**kind, **{field: high})
    for mode in fields["mode"]["selector"]["select"]["options"]:
        _fields(colors=["#FF0000"], mode=mode)

    # A pattern to save is offered the very same fields, after its name.
    to_save = dict(services[SERVICE_SAVE_PATTERN]["fields"])
    assert next(iter(to_save)) == "name"
    del to_save["name"]
    assert to_save == fields
    assert list(to_save) == list(fields)


@pytest.mark.parametrize("name", ["strings.json", "translations/en.json"])
def test_every_field_and_mode_has_its_text(name):
    """Home Assistant shows a field with no text under its bare key."""
    texts = json.loads((_INTEGRATION / name).read_text())

    assert list(texts["services"]) == list(_ACTIONS)
    for service, schema in _ACTIONS.items():
        action = texts["services"][service]
        assert action["name"]
        assert action["description"]
        assert set(action.get("fields", {})) == _schema_fields(schema)
        for field in action.get("fields", {}).values():
            assert field["name"]
            assert field["description"]
    assert list(texts["selector"]["pattern_mode"]["options"]) == [
        str(mode) for mode in range(PATTERN_MAX_CUSTOM_MODE + 1)
    ]


def test_overlays_are_named_by_the_effect_and_each_can_be_left_out():
    """Snow and lightning are on or off, and one not given is not changed."""
    entity = {"entity_id": "light.front_house"}

    def fields(**data):
        checked = _OVERLAYS_SCHEMA({**entity, **data})
        del checked["entity_id"]
        return checked

    assert fields(name="Xmas", snow="on") == {"name": "Xmas", "snow": True}
    assert fields(name="Xmas", lightning=False) == {"name": "Xmas", "lightning": False}
    with pytest.raises(vol.Invalid):
        _OVERLAYS_SCHEMA({**entity, "snow": True})
    with pytest.raises(vol.Invalid):
        _OVERLAYS_SCHEMA({**entity, "name": "Xmas", "snow": "lots"})
    with pytest.raises(vol.Invalid):
        _OVERLAYS_SCHEMA({**entity, "name": "Xmas", "rain": True})


def test_pattern_to_save_is_described_in_the_words_of_one_to_show():
    """The shared fields read the same in both actions, and the name gives its limit."""
    services = json.loads((_INTEGRATION / "strings.json").read_text())["services"]
    to_save = dict(services[SERVICE_SAVE_PATTERN]["fields"])
    name = to_save.pop("name")

    assert to_save == services[SERVICE_SHOW_PATTERN]["fields"]
    assert f"up to {PATTERN_NAME_MAX_LENGTH} " in name["description"]


def test_strings_and_their_english_translation_are_the_same():
    """A custom integration is shown its translations, not strings.json."""
    assert json.loads((_INTEGRATION / "strings.json").read_text()) == json.loads(
        (_INTEGRATION / "translations" / "en.json").read_text()
    )
